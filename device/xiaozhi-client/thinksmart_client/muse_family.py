"""Muse family tasks, local knowledge search and scheduled cards for a single display."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from aiohttp import web
import thinksmart_muse_family as family
import thinksmart_muse_library as library
import thinksmart_muse_inbox as inbox
import thinksmart_muse_storage as ws
import thinksmart_tz as tz
from . import muse_api

log = logging.getLogger(__name__)


class _ForbiddenError(PermissionError):
    def __init__(self, msg: str, permission: str = ''):
        super().__init__(msg)
        self.permission = permission


def _client_busy_non_airplay(client) -> bool:
    intercom_fn = getattr(client, '_intercom_active', None)
    if callable(intercom_fn) and intercom_fn():
        return True
    muse_call_fn = getattr(client, '_muse_call_active', None)
    if callable(muse_call_fn) and muse_call_fn():
        return True
    in_turn_fn = getattr(client, 'in_turn', None)
    if callable(in_turn_fn) and in_turn_fn():
        return True
    prev = getattr(client, 'preview', None)
    if prev is not None and not prev.done():
        return True
    for attr in ('uploading', 'awaiting_text', 'ring', 'ptt_held'):
        if getattr(client, attr, False):
            return True
    st = str(getattr(client, 'state', 'idle') or 'idle').lower()
    if st in ('listening', 'thinking', 'speaking', 'connecting'):
        return True
    return False


class FamilyRuntime:
    def __init__(self, client, enabled, allowed, collect, publish, monitor, store=None):
        self.client = client
        self.enabled = enabled
        self.allowed = allowed
        self.collect = collect
        self.publish = publish
        self.monitor = monitor
        self.store = store or family.Store()
        self.workers = []
        self.scan_task = None
        self.last_scan = 0.0
        self.logged = {}
        self.inbox_lock = asyncio.Lock()

    def permitted(self, key):
        return self.enabled() and self.allowed(key)

    async def start(self, app):
        self.workers = [
            asyncio.create_task(self.loop(self.tick, 20)),
            asyncio.create_task(self.loop(self.maintenance, 45)),
        ]

    async def stop(self, app):
        tasks = self.workers + ([self.scan_task] if self.scan_task else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def loop(self, fn, interval):
        await asyncio.sleep(6)
        while True:
            try:
                if self.enabled() and self.store.path.exists():
                    await fn()
            except Exception as exc:
                # No private file names, snippets or task labels in logs. The same trouble is noted once
                # until something changes: the pages show the reason all the time.
                why = (type(exc).__name__, str(exc))
                if self.logged.get(fn.__name__) != why:
                    self.logged[fn.__name__] = why
                    log.warning('Muse family %s: %s', fn.__name__, type(exc).__name__)
            await asyncio.sleep(interval)

    async def scan(self, force=False, *, stale_s=300):
        if self.scan_task is None or self.scan_task.done():
            if not force:
                info = await asyncio.to_thread(self.store.library_info)
                fresh = bool(info.get('at')) and (time.time() - float(info.get('at') or 0) <= stale_s)
                if not info.get('queued') and (fresh or time.monotonic() - self.last_scan < 12):
                    return info
                # Another reader may already have started the queued scan.
                if self.scan_task and not self.scan_task.done():
                    return await asyncio.shield(self.scan_task)
            task = asyncio.create_task(asyncio.to_thread(library.refresh, self.store))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            self.scan_task = task
        info = await asyncio.shield(self.scan_task)
        self.last_scan = time.monotonic()
        return info

    async def maintenance(self):
        st = self.store
        cfg = await asyncio.to_thread(st.settings)
        if cfg['library']:
            if not self.permitted('storage_read'):
                await asyncio.to_thread(st.revoke)
            else:
                cfg = await asyncio.to_thread(library.reconcile, st)
                if not cfg['library']:
                    return
                info = await asyncio.to_thread(st.library_info)
                if info.get('queued') or time.time() - info.get('at', 0) > 900:
                    await self.scan(True)
                    self.logged.pop('maintenance', None)

    async def digest(self, slot, now, cfg):
        if slot not in ('morning', 'evening'):
            raise family.FamilyError('请选择晨报或晚报')
        sections = [s for s in cfg['sections'] if s in family.SECTIONS[1:7]]
        brief, health, news = {}, '', []
        if sections:
            try:
                result = await self.collect({'sections': sections})
                brief = json.loads(result.body).get('brief', {})
            except Exception:
                log.warning('Muse family: local brief unavailable')
        if 'health' in cfg['sections'] and self.permitted('monitor_read'):
            with contextlib.suppress(Exception):
                health = await self.monitor()
        if 'news' in cfg['sections'] and cfg['news_url']:
            try:
                news = await asyncio.wait_for(asyncio.to_thread(library.news, cfg['news_url']), 10)
            except Exception:
                news = ['订阅源暂不可用']
        tasks = await asyncio.to_thread(self.store.tasks, True)
        return family.edition(slot, now, cfg, tasks, brief, health=health, news=news)

    async def present(self, title, body, badge, speak=False):
        if not self.permitted('notify_card') or not self.permitted('home_read'):
            return {}
        response = await self.publish(
            dict(title=title, body=body[:1150], popup=True, speak=speak, badge=badge)
        )
        result = json.loads(response.body)
        return {k: result[k] for k in ('logged', 'id', 'silent', 'popup_queued', 'spoken') if k in result}

    async def tick(self, now=None):
        if not self.permitted('home_read') or _client_busy_non_airplay(self.client):
            return
        now = now or tz.local_now()
        st = self.store
        cfg = await asyncio.to_thread(st.settings)
        if self.permitted('notify_card'):
            slot = await asyncio.to_thread(st.scheduled, cfg, now)
            if slot:
                data = await self.digest(slot, now, cfg)
                if not _client_busy_non_airplay(self.client) and cfg == await asyncio.to_thread(
                    st.settings
                ):
                    if await asyncio.to_thread(st.save_edition, data, now):
                        result = {}
                        speak_ok = bool(cfg['speak']) and not muse_api._client_busy_for_speak(self.client)
                        try:
                            result = await self.present(
                                data['title'],
                                '\n'.join('• ' + s for s in data['lines'][:3])
                                + ('\n更多内容见 Muse 家庭助手' if len(data['lines']) > 3 else ''),
                                '家庭简报',
                                speak_ok,
                            )
                        finally:
                            # Also when showing it failed with an error: the next round tries again.
                            if not result.get('logged'):
                                await asyncio.to_thread(st.retry_edition, slot, now)
            tasks = await asyncio.to_thread(st.reminders, now, consume=False)
            if tasks:
                batch = tasks[:5]
                result = await self.present('待办提醒', '\n'.join(family.summary(t) for t in batch), '任务卡')
                if result.get('logged'):
                    await asyncio.to_thread(st.ack_reminders, batch, now)
        if cfg['report'] or cfg['phone']:
            outgoing = await asyncio.to_thread(st.outgoing, int(now.timestamp()))
            if outgoing:
                key, item = outgoing
                ok = False
                try:
                    code, result = await muse_api.push_report(
                        self.client, item['text'], category='report', source='family', log_inbox=False
                    )
                    ok = code == 200 and result.get('ok') is True
                finally:
                    await asyncio.to_thread(st.sent, key, item['token'], ok, int(now.timestamp()))

    def desk_note(self, p):
        note = family.clean(p.get('note'), 48, optional=True)
        hours = p.get('hours', 24)
        if type(hours) is not int or not 1 <= hours <= 168:
            raise family.FamilyError('留言时长为 1 至 168 个小时')
        expiry = int(time.time()) + hours * 3600 if note else 0
        with self.store.db() as c:
            self.store.put(c, 'desk_note', dict(text=note, expires=expiry))
        return dict(saved=bool(note), expires=expiry)

    def desktop(self):
        # Read only the local summary. No NAS access, document text or cloud history.
        st = self.store
        if not st.path.exists():
            return dict(tasks=[], total=0, note='', pending=0)
        expired_note = False
        with st.db(write=False) as c:
            note = st.get(c, 'desk_note', {})
            pending = sum(r.get('state') == 'pending' for r in st.get(c, 'receipts', [])) if self.permitted('storage_read') else 0
            if note and note['expires'] <= time.time():
                expired_note = True
                note = {}
            tasks = st.tasks_from(c)
        if expired_note:
            with contextlib.suppress(Exception):
                with st.db(write=True) as c:
                    cur = st.get(c, 'desk_note', {})
                    if cur and cur.get('expires', 0) <= time.time():
                        st.put(c, 'desk_note', {})
        # Only the featured checklist takes precedence over upcoming dates.
        tasks[1:] = sorted(tasks[1:], key=lambda t: t['due'] or '9999')
        rows = []
        for t in tasks[:4]:
            todo = [i['text'] for i in t['items'] if not i['done']]
            total = len(t['items'])
            rows.append(dict(title=t['title'], due=t['due'], pinned=t['pinned'],
                             todo=todo[:3] if not rows else [], done=total - len(todo), total=total))
        return dict(tasks=rows, total=len(tasks), note=note.get('text', ''), pending=pending)

    async def handle(self, p, *, screen=False):
        if not self.enabled():
            return web.json_response(
                dict(ok=False, error='Muse 插件未开启', disabled=True),
                status=409,
                headers={'Cache-Control': 'no-store'},
                dumps=family.dump,
            )

        async def execute():
            st = self.store
            action = p.get('action', 'list')
            if not isinstance(action, str):
                raise family.FamilyError('任务操作无效')
            if not self.permitted('home_read'):
                raise _ForbiddenError('后台「Muse 云电脑 → 权限」里还没允许「看课表、打卡、倒数日」', 'home_read')
            if action == 'desktop':
                if not screen:
                    raise _ForbiddenError('桌面概览仅供本机显示', 'home_read')
                return await asyncio.to_thread(self.desktop)
            if action == 'desk_note':
                if not self.permitted('home_write') or not self.permitted('notify_card'):
                    missing = 'home_write' if not self.permitted('home_write') else 'notify_card'
                    raise _ForbiddenError('桌面留言要在后台「Muse 云电脑 → 权限」里允许「改课表、打卡、留言」和「主动说话、弹卡片」', missing)
                return await asyncio.to_thread(self.desk_note, p)
            if action in ('receive', 'receipts', 'confirm_file'):
                if not self.permitted('storage_read'):
                    raise _ForbiddenError('后台「Muse 云电脑 → 权限」里还没允许「看文件」', 'storage_read')
                if action == 'receive' and not screen:
                    if not self.permitted('storage_write') or not self.permitted('notify_card'):
                        missing = 'storage_write' if not self.permitted('storage_write') else 'notify_card'
                        raise _ForbiddenError('收文件要在后台「Muse 云电脑 → 权限」里允许「改文件」和「主动说话、弹卡片」', missing)
                    if self.inbox_lock.locked():
                        raise family.FamilyError('正在处理上一个文件，请稍后重试')
                    async with self.inbox_lock:
                        row, card, duplicate = await asyncio.to_thread(inbox.receive, st, p, tz.local_now())
                        receipt = dict(
                            saved=True,
                            duplicate=duplicate,
                            location=row['source'],
                            path=row['path'],
                            size=row['size'],
                            recognized=bool(row['excerpt']),
                        )
                        if duplicate:
                            return dict(receipt, id=row.get('cid', ''), logged=bool(row.get('cid')), popup_queued=False)
                        if not self.permitted('storage_read') or not self.permitted('notify_card'):
                            return dict(saved=True, logged=False, popup_queued=False)
                        res = await self.publish(card)
                        meta = json.loads(res.body)
                        if meta.get('logged') and meta.get('id'):
                            await asyncio.to_thread(inbox.set_card, st, row['id'], meta['id'])
                        return dict(
                            receipt,
                            id=meta.get('id', ''),
                            logged=bool(meta.get('logged')),
                            popup_queued=bool(meta.get('popup_queued')),
                            silent=bool(meta.get('silent')),
                            spoken=False,
                        )
                if not screen or action == 'receive':
                    raise _ForbiddenError('请在本屏核对收件记录', 'storage_read')
                if action == 'receipts':
                    return dict(
                        receipts=await asyncio.to_thread(inbox.listing, st),
                        editable=self.permitted('home_write'),
                    )
                if p.get('mode') != 'save' and not self.permitted('home_write'):
                    raise _ForbiddenError('后台「Muse 云电脑 → 权限」里还没允许「改课表、打卡、留言」', 'home_write')
                if p.get('mode') == 'remind' and not self.permitted('notify_card'):
                    raise _ForbiddenError('后台「Muse 云电脑 → 权限」里还没允许「主动说话、弹卡片」', 'notify_card')
                row = await asyncio.to_thread(inbox.confirm, st, p, tz.local_now())
                mode = row['state']
                if row.get('cid'):
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            muse_api.mark_inbox_card_action,
                            row['cid'],
                            'mi_' + mode + '_' + row['id'],
                            inbox.LABELS[mode],
                            True,
                            '本屏已处理',
                        )
                return dict(state=mode, task_id=row.get('task_id', ''))
            if action == 'pin' and screen:
                if not st.path.exists():
                    return {'pin': None}
                tasks = await asyncio.to_thread(st.tasks)
                t = next((t for t in tasks if t['pinned']), None)
                return {
                    'pin': {
                        'id': t['id'],
                        'title': t['title'],
                        'due': t['due'],
                        'total': len(t['items']),
                        'done': sum(i['done'] for i in t['items']),
                    }
                    if t
                    else None
                }
            if action in family.MUTATIONS:
                if not self.permitted('home_write'):
                    raise _ForbiddenError('后台「Muse 云电脑 → 权限」里还没允许「改课表、打卡、留言」', 'home_write')
                task, changed = await asyncio.to_thread(st.change, p)
                out = dict(task=task, changed=changed)
                if changed and not screen and action in ('create', 'append', 'update', 'restore'):
                    try:
                        out.update(
                            await self.present(
                                task['title'],
                                family.summary(task) + '\n打开 Muse → 家庭助手，勾选清单。',
                                '任务卡',
                            )
                        )
                    except Exception:
                        log.debug('Muse family present card failed after mutation', exc_info=True)
                return out
            cfg = await asyncio.to_thread(st.settings)
            if action == 'list':
                items = await asyncio.to_thread(st.tasks, p.get('history') is True)
                if screen:
                    info = await asyncio.to_thread(st.library_info) if cfg['library'] else {}
                    if not self.permitted('storage_read'):
                        info = {}
                    info.pop('skipped', None)
                    return dict(
                        tasks=items,
                        library=cfg['library'] and self.permitted('storage_read'),
                        library_source=cfg['source'] if self.permitted('storage_read') else '',
                        library_mode=cfg['library_mode'],
                        library_scope=info.pop('scope', '') if self.permitted('storage_read') else '',
                        info=info,
                        editable=self.permitted('home_write'),
                        report=cfg['report'],
                        times={k: cfg[k] if cfg[k + '_on'] else '' for k in ('morning', 'evening')},
                        **(await asyncio.to_thread(st.recent)),
                    )
                task_id = p.get('id')
                if task_id:
                    return dict(tasks=[t for t in items if t['id'] == task_id])
                return dict(
                    tasks=[
                        {k: v for k, v in t.items() if k != 'items'} | {'progress': family.summary(t)}
                        for t in items
                    ]
                )
            if action == 'brief':
                data = await self.digest(p.get('slot', 'morning'), tz.local_now(), cfg)
                return dict(edition=data)
            if action in ('search', 'refresh', 'source'):
                if not self.permitted('storage_read') or not screen and not cfg['cloud']:
                    raise _ForbiddenError('家里的资料还没授权：后台「Muse 云电脑 → 权限」里允许「看文件」；从手机上搜，还要打开「手机 Muse 也能搜」', 'storage_read')
                if not cfg['library']:
                    raise family.FamilyError('先到后台「Muse 云电脑 → 家庭与文件」里打开「让 Muse 能搜家里的资料」')
                if action == 'source':
                    info = await asyncio.to_thread(st.library_info)
                    if not info.get('at'):
                        info = await self.scan(False)
                else:
                    info = await self.scan(action == 'refresh')
                if not self.permitted('storage_read'):
                    raise _ForbiddenError('后台「Muse 云电脑 → 权限」里「看文件」关掉了', 'storage_read')
                info = {k: info[k] for k in ('count', 'at', 'partial', 'ignored') if k in info}
                if action == 'refresh':
                    return dict(info=info)
                tag = family.clean(p.get('tag'), 32) if action == 'source' else ''
                query = '' if tag else family.clean(p.get('query'), 100)
                page = p.get('page', 0)
                if type(page) is not int or page < 0:
                    raise family.FamilyError('页码不正确')
                hits = await asyncio.to_thread(
                    library.search, st, query, cloud=not screen, tag=tag, page=page
                )
                return dict(hits=hits, info=info)
            raise family.FamilyError('不支持的家庭助手操作')

        try:
            result = dict(ok=True, **await execute())
            code = 200
        except PermissionError as exc:
            perm = getattr(exc, 'permission', '')
            result = dict(ok=False, error=str(exc), forbidden=True)
            if perm:
                result['permission'] = perm
            code = 403
        except (family.FamilyError, ws.StorageError) as exc:
            code, result = 400, dict(ok=False, error=str(exc))
        except Exception as exc:
            log.warning('Muse family request failed: %s', type(exc).__name__)
            code, result = 503, dict(ok=False, error='家庭助手暂时不可用，请检查存储空间与资料授权')
        return web.json_response(
            result, status=code, headers={'Cache-Control': 'no-store'}, dumps=family.dump
        )
