"""Per-display Muse task and digest store. Only ubuntu services open this database."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import thinksmart_tz as tz

ROOT = Path('/home/ubuntu/.config/thinksmart-client/muse-family')
SECTIONS = ('tasks', 'weather', 'alarms', 'schedules', 'checkins', 'countdowns', 'messages', 'health', 'news')
DEFAULT = dict(
    morning='08:00',
    evening='21:00',
    morning_on=False,
    evening_on=False,
    sections=list(SECTIONS[:-1]),
    speak=False,
    phone=False,
    report=False,
    news_url='',
    library=False,
    library_mode='auto',
    folder='知识库',
    cloud=False,
    source='',
    revision='',
)
MUTATIONS = {'create', 'append', 'set', 'update', 'snooze', 'complete', 'cancel', 'restore'}
MAX_TASKS = 40
MAX_ITEMS = 32


class FamilyError(ValueError):
    pass


def clean(value, cap, optional=False):
    if (
        not isinstance(value, str)
        or len(value) > cap
        or re.search(r'[\x00-\x1f\x7f\ud800-\udfff]', value)
        or not optional
        and not value.strip()
    ):
        raise FamilyError(f'请填写有效文字，最多 {cap} 字')
    return value.strip()


def identifier():
    return secrets.token_hex(8)


def dump(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def deadline(value):
    if value == '':
        return ''
    value = clean(value, 16).replace('T', ' ')
    try:
        date = datetime.strptime(value, '%Y-%m-%d %H:%M')
    except ValueError:
        raise FamilyError('截止时间格式为 YYYY-MM-DD HH:MM，使用本屏当地时间') from None
    return date.strftime('%Y-%m-%d %H:%M')


def validate_settings(data, old, binding):
    new = dict(old)
    for key, value in data.items():
        if key not in DEFAULT or key in ('source', 'revision'):
            raise FamilyError('未知设置')
        if type(value) is not type(DEFAULT[key]):
            raise FamilyError('设置类型错误')
        if key in ('morning', 'evening') and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
            raise FamilyError('请设置有效的 24 小时时间')
        if key == 'sections':
            if not value or any(s not in SECTIONS for s in value):
                raise FamilyError('请至少选择一个简报栏目')
            value = list(dict.fromkeys(value))
        if key == 'library_mode' and value not in ('auto', 'local', 'nas'):
            raise FamilyError('请选择自动、本机或 NAS')
        if key == 'folder':
            import thinksmart_muse_storage as storage

            try:
                value = clean(value, 160)
                parts = storage._parts(value)
                if any(x.startswith('.') for x in parts):
                    raise FamilyError('请选择非隐藏的工作区子目录')
            except storage.StorageError:
                raise FamilyError('请选择工作区内的子目录，不能选择根目录') from None
        if key == 'news_url' and value:
            value = clean(value, 800)
            uri = urlsplit(value)
            if (
                uri.scheme != 'https'
                or not uri.hostname
                or uri.username is not None
                or uri.port not in (443, None)
                or uri.query
                or uri.fragment
                or '@' in value
                or '%' in uri.netloc
                or not re.fullmatch(r'[a-zA-Z0-9.-]+', uri.hostname)
                or '.' not in uri.hostname
            ):
                raise FamilyError('请输入不含账号、参数的公开 HTTPS RSS 地址')
        new[key] = value
    if new['morning_on'] and new['evening_on'] and new['morning'] == new['evening']:
        raise FamilyError('晨报和晚报需要设置不同时间')
    if new['library']:
        if new['library_mode'] == 'nas' and (binding[0] != 'nas' or not binding[1]):
            raise FamilyError('请先在存储空间授权 NAS 文件夹')
        if new['library_mode'] == 'local' and binding[0] != 'local':
            raise FamilyError('本机知识库的位置无效')
        if not old['library'] or any(k in data for k in ('library', 'library_mode', 'folder')):
            new.update(source=binding[0], revision=binding[1])
            if old['library'] and source_key(old) != source_key(new):
                new['cloud'] = False
    else:
        new.update(source='', revision='', cloud=False)
    return new


def source_key(cfg):
    return (cfg['library'], cfg['source'], cfg['revision'], cfg['folder'])


def summary(task):
    todo = [i['text'] for i in task['items'] if not i['done']]
    line = f'{task["title"]} · {len(task["items"]) - len(todo)}/{len(task["items"])}'
    if task['state'] == 'cancelled':
        return line + ' 已取消'
    return line + (' · 还差' + '、'.join(todo[:3])[:110] if todo else ' · 已完成')


def _items(labels, existing=()):
    if not isinstance(labels, list) or not labels or len(labels) + len(existing) > MAX_ITEMS:
        raise FamilyError(f'清单需要 1 至 {MAX_ITEMS} 项')
    seen = {i['text'] for i in existing}
    out = []
    for value in labels:
        text = clean(value, 72)
        if text in seen:
            raise FamilyError('清单中已有同名项目')
        seen.add(text)
        out.append(dict(id=identifier(), text=text, done=False))
    return out


def _edit(t, p, now):
    action = p['action']
    if action == 'restore':
        if t['state'] == 'done':
            for item in t['items']:
                item['done'] = False
        t.update(state='open', pinned=True, reminded='', snooze=0)
    elif action == 'cancel':
        t.update(state='cancelled', pinned=False, snooze=0)
        return
    elif t['state'] == 'cancelled':
        raise FamilyError('请先恢复已取消的清单')
    elif action == 'append':
        t['items'] += _items(p.get('items'), t['items'])
    elif action == 'set':
        item = next((x for x in t['items'] if x['id'] == p.get('item_id')), None)
        if not item or type(p.get('done')) is not bool:
            raise FamilyError('请指定条目编号及勾选状态')
        item['done'] = p['done']
    elif action == 'complete':
        for item in t['items']:
            item['done'] = True
    elif action == 'snooze':
        minutes = p.get('minutes', 15)
        if type(minutes) is not int or not 1 <= minutes <= 1440 or t['state'] != 'open':
            raise FamilyError('稍后提醒仅限待办任务，范围为 1 至 1440 分钟')
        t['snooze'] = now + 60 * minutes
    if action in ('create', 'update'):
        for key, limit in (('title', 60), ('who', 25)):
            if key in p:
                t[key] = clean(p[key], limit, key == 'who')
        if 'due' in p:
            due = deadline(p['due'])
            if t['due'] != due:
                t.update(due=due, reminded='', snooze=0)
        if 'pinned' in p:
            if type(p['pinned']) is not bool:
                raise FamilyError('置顶参数无效')
            t['pinned'] = p['pinned']
    if all(i['done'] for i in t['items']):
        t.update(state='done', pinned=False, snooze=0)
    elif t['state'] == 'done':
        t.update(state='open', pinned=True, reminded='')


_INIT_DBS: set[tuple[str, int]] = set()
_REQUIRED_TABLES = ('kv', 'tasks', 'requests', 'docs', 'editions')


class Store:
    def __init__(self, root=None):
        self.root = Path(root or ROOT)
        self.path = self.root / 'family.sqlite'

    @staticmethod
    def _ensure_tables(c):
        c.execute('CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL)')
        c.execute(
            'CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, state TEXT, stamp INT, data TEXT)'
        )
        c.execute('CREATE TABLE IF NOT EXISTS requests(k TEXT PRIMARY KEY, sig TEXT, id TEXT)')
        c.execute('CREATE TABLE IF NOT EXISTS docs(path TEXT PRIMARY KEY, tag TEXT, data TEXT)')
        c.execute('CREATE TABLE IF NOT EXISTS editions(k TEXT PRIMARY KEY, data TEXT, at INT)')

    @contextlib.contextmanager
    def db(self, *, write=True):
        if write or not self.path.exists():
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as c:
                c.execute('PRAGMA busy_timeout=5000')
                c.execute('PRAGMA secure_delete=ON')
                try:
                    key = (str(self.path), os.stat(self.path).st_ino)
                except OSError:
                    key = None
                if key is None or key not in _INIT_DBS:
                    with contextlib.suppress(sqlite3.OperationalError):
                        c.execute('PRAGMA journal_mode=WAL')
                        c.execute('PRAGMA synchronous=NORMAL')
                c.execute('BEGIN IMMEDIATE')
                if key is None or key not in _INIT_DBS:
                    self._ensure_tables(c)
                    if key is not None:
                        if len(_INIT_DBS) > 32:
                            _INIT_DBS.clear()
                        _INIT_DBS.add(key)
                yield c
                c.commit()
            return
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as c:
            c.execute('PRAGMA busy_timeout=5000')
            try:
                key = (str(self.path), os.stat(self.path).st_ino)
            except OSError:
                key = None
            if key is None or key not in _INIT_DBS:
                have = c.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('kv','tasks','requests','docs','editions')"
                ).fetchone()[0]
                if have < len(_REQUIRED_TABLES):
                    c.execute('BEGIN IMMEDIATE')
                    self._ensure_tables(c)
                    c.commit()
                if key is not None:
                    if len(_INIT_DBS) > 32:
                        _INIT_DBS.clear()
                    _INIT_DBS.add(key)
            yield c

    @staticmethod
    def get(c, key, default=None):
        row = c.execute('SELECT v FROM kv WHERE k=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def put(c, key, value):
        c.execute('INSERT OR REPLACE INTO kv VALUES(?,?)', (key, dump(value)))

    def config(self, c):
        return dict(DEFAULT, **self.get(c, 'settings', {}))

    def settings(self):
        if not self.path.exists():
            return DEFAULT.copy()
        with self.db(write=False) as c:
            return self.config(c)

    def configure(self, data, binding):
        with self.db() as c:
            old = self.config(c)
            new = validate_settings(data, old, binding)
            if source_key(old) != source_key(new) or (not new['library'] and old['library_mode'] != new['library_mode']):
                self.clear_docs(c)
            if not new['phone'] or not new['report']:
                self.put(
                    c,
                    'outbox',
                    {
                        k: v
                        for k, v in self.get(c, 'outbox', {}).items()
                        if new['phone' if k.startswith('brief:') else 'report']
                    },
                )
            self.put(c, 'settings', new)
            return new

    def clear_docs(self, c):
        c.execute('DELETE FROM docs')
        self.put(c, 'receipts', [])
        self.put(c, 'receipt_binding', None)
        self.put(c, 'scan', {})
        self.put(c, 'refresh', False)
        self.put(c, 'make_folder', False)
        self.put(c, 'generation', identifier())

    def revoke(self):
        if self.path.exists():
            with self.db() as c:
                cfg = self.config(c)
                self.clear_docs(c)
                self.put(c, 'settings', dict(cfg, library=False, cloud=False, source='', revision=''))

    def request_scan(self, make_folder=False):
        with self.db() as c:
            if not self.config(c)['library']:
                raise FamilyError('先到后台「Muse 云电脑 → 家庭与文件」里打开「让 Muse 能搜家里的资料」')
            if make_folder:
                self.put(c, 'make_folder', True)
            self.put(c, 'refresh', True)

    def library_info(self):
        if not self.path.exists():
            return {}
        with self.db(write=False) as c:
            return dict(
                self.get(c, 'scan', {}),
                queued=self.get(c, 'refresh', False),
                scope=self.get(c, 'generation', ''),
            )

    def tasks(self, history=False):
        if not self.path.exists():
            return []
        with self.db(write=False) as c:
            return self.tasks_from(c, history=history)

    def tasks_from(self, c, history=False):
        sql = "SELECT data FROM tasks WHERE state='open' ORDER BY stamp DESC"
        tasks = [json.loads(row[0]) for row in c.execute(sql)]
        pinned = self.get(c, 'explicit_pin')
        tasks.sort(key=lambda t: (not t['pinned'], t['id'] != pinned, t['due'] or '9999'))
        if history:
            tasks += [
                json.loads(r[0])
                for r in c.execute(
                    "SELECT data FROM tasks WHERE state!='open' ORDER BY stamp DESC LIMIT 20"
                )
            ]
        return tasks

    def _save(self, c, task):
        c.execute(
            'INSERT OR REPLACE INTO tasks VALUES(?,?,?,?)',
            (task['id'], task['state'], task['updated'], dump(task)),
        )

    def change(self, p, now=None, *, transaction=None):
        action = p.get('action')
        if not isinstance(action, str) or action not in MUTATIONS:
            raise FamilyError('不支持的任务操作')
        stamp = int(now if now is not None else time.time())
        key = clean(p.get('request_id', ''), 96, True)
        signature = hashlib.sha256(dump(sorted(p.items())).encode()).hexdigest()
        if action in ('create', 'append') and not key:
            raise FamilyError('请提供本次新增操作的 request_id')
        with (contextlib.nullcontext(transaction) if transaction is not None else self.db()) as c:
            if key:
                rec = c.execute('SELECT sig,id FROM requests WHERE k=?', (key,)).fetchone()
                if rec:
                    if rec[0] != signature:
                        raise FamilyError('请勿将同一 request_id 用于不同操作')
                    row = c.execute('SELECT data FROM tasks WHERE id=?', (rec[1],)).fetchone()
                    if not row:
                        raise FamilyError('原清单已归档')
                    return json.loads(row[0]), False
            if action == 'create':
                task = dict(
                    id=identifier(),
                    title=clean(p.get('title'), 60),
                    who='',
                    items=_items(p.get('items')),
                    pinned=True,
                    due='',
                    state='open',
                    version=0,
                    reminded='',
                    snooze=0,
                    created=stamp,
                )
            else:
                row = c.execute('SELECT data FROM tasks WHERE id=?', (clean(p.get('id'), 32),)).fetchone()
                if not row:
                    raise FamilyError('清单不存在，请刷新')
                task = json.loads(row[0])
                if type(p.get('version')) is not int or task['version'] != p['version']:
                    raise FamilyError('清单已被修改，请刷新后再操作')
            _edit(task, p, stamp)
            if action in ('create', 'update') and p.get('pinned') is True and task['pinned']:
                self.put(c, 'explicit_pin', task['id'])
            elif not task['pinned'] and self.get(c, 'explicit_pin') == task['id']:
                self.put(c, 'explicit_pin', None)
            if (
                task['state'] == 'open'
                and c.execute(
                    "SELECT count(*) FROM tasks WHERE state='open' AND id<>?", (task['id'],)
                ).fetchone()[0]
                >= MAX_TASKS
            ):
                raise FamilyError('待办最多保留 40 张，请先完成或取消部分清单')
            task.update(version=task['version'] + 1, updated=stamp)
            self._save(c, task)
            c.execute(
                "DELETE FROM tasks WHERE state!='open' AND id NOT IN (SELECT id FROM tasks WHERE state!='open' ORDER BY stamp DESC, rowid DESC LIMIT 40)"
            )
            if key:
                c.execute('INSERT INTO requests VALUES(?,?,?)', (key, signature, task['id']))
                c.execute('DELETE FROM requests WHERE rowid <= (SELECT max(rowid) FROM requests)-1024')
            if self.config(c)['report']:
                self.enqueue(c, task['id'], summary(task), stamp + 86400, stamp + 12)
            return task, True

    @staticmethod
    def _due(t, stamp, local):
        if t['snooze']:
            return t['snooze'] <= stamp
        return bool(t['due'] and t['due'] <= local and t['reminded'] != t['due'])

    def reminders(self, now, *, consume=True):
        stamp, local = now.timestamp(), now.strftime('%Y-%m-%d %H:%M')
        due = [t for t in self.tasks() if self._due(t, stamp, local)]
        if consume and due:
            self.ack_reminders(due, now)
        return due

    def ack_reminders(self, batch, now):
        # A user may edit or snooze a task while the card is being delivered.
        local = now.strftime('%Y-%m-%d %H:%M')
        with self.db() as c:
            for sent in batch:
                row = c.execute("SELECT data FROM tasks WHERE id=? AND state='open'", (sent['id'],)).fetchone()
                if not row:
                    continue
                t = json.loads(row[0])
                if t['version'] != sent['version'] or not self._due(t, now.timestamp(), local):
                    continue
                t['snooze'] = 0
                if t['due'] and t['due'] <= local:
                    t['reminded'] = t['due']
                self._save(c, t)

    def enqueue(self, c, key, text, expires, after):
        queue = self.get(c, 'outbox', {})
        queue[key] = dict(text=text[:350], expires=expires, after=after, token=identifier(), attempts=0)
        self.put(c, 'outbox', dict(list(queue.items())[-48:]))

    def outgoing(self, now):
        with self.db() as c:
            cfg = self.config(c)
            old = self.get(c, 'outbox', {})
            q = {
                k: v
                for k, v in old.items()
                if v['expires'] > now and cfg['phone' if k.startswith('brief:') else 'report']
            }
            if q != old:
                self.put(c, 'outbox', q)
            return next(((k, v) for k, v in q.items() if v['after'] <= now), None)

    def sent(self, key, token, ok, now):
        with self.db() as c:
            queue = self.get(c, 'outbox', {})
            if queue.get(key, {}).get('token') != token:
                return
            if ok:
                del queue[key]
            else:
                v = queue[key]
                v['attempts'] += 1
                v['after'] = now + min(900, 30 * 2 ** min(v['attempts'], 5))
            self.put(c, 'outbox', queue)

    def recent(self):
        if not self.path.exists():
            return dict(editions=[], waiting=0)
        with self.db(write=False) as c:
            return dict(
                editions=[
                    json.loads(r[0]) for r in c.execute('SELECT data FROM editions ORDER BY at DESC LIMIT 14')
                ],
                waiting=len(self.get(c, 'outbox', {})),
            )

    def scheduled(self, cfg, now):
        current = now.hour * 60 + now.minute
        with self.db(write=False) as c:
            for slot in ('morning', 'evening'):
                h, m = map(int, cfg[slot].split(':'))
                if not cfg[slot + '_on'] or not 0 <= current - h * 60 - m < 10:
                    continue
                key = now.date().isoformat() + '-' + slot
                if self.get(c, 'retry_' + slot) == key or not c.execute(
                    'SELECT 1 FROM editions WHERE k=?', (key,)
                ).fetchone():
                    return slot
        return ''

    def retry_edition(self, slot, now):
        with self.db() as c:
            self.put(c, 'retry_' + slot, now.date().isoformat() + '-' + slot)

    def save_edition(self, data, now):
        stamp = int(now.timestamp())
        key = now.date().isoformat() + '-' + data['slot']
        with self.db() as c:
            # Claim only a confirmed failure. The archive and phone queue stay single-copy.
            retry_key = 'retry_' + data['slot']
            if self.get(c, retry_key) == key:
                self.put(c, retry_key, '')
                c.execute('UPDATE editions SET data=? WHERE k=?', (dump(data), key))
                return True
            if not c.execute(
                'INSERT OR IGNORE INTO editions VALUES(?,?,?)', (key, dump(data), stamp)
            ).rowcount:
                return False
            c.execute(
                'DELETE FROM editions WHERE k NOT IN (SELECT k FROM editions ORDER BY at DESC LIMIT 14)'
            )
            if self.config(c)['phone']:
                self.enqueue(
                    c, 'brief:' + key, data['title'] + '。' + ' '.join(data['lines']), stamp + 7200, stamp
                )
        return True


def edition(slot, now, cfg, tasks, brief, *, health='', news=()):
    morning = slot == 'morning'
    day = now.date() + timedelta(days=0 if morning else 1)
    label = '今天' if morning else '明天'
    lines = []
    pending = [t for t in tasks if t['state'] == 'open']
    pending.sort(key=lambda t: (t['due'] or '9999', not t['pinned']))
    if 'tasks' in cfg['sections']:
        if not morning:
            completed = sum(
                t['state'] == 'done' and tz.local_dt(t['updated']).date() == now.date() for t in tasks
            )
            lines.append(f'今天完成 {completed} 张清单，还有 {len(pending)} 张待办')
        for t in pending[:3]:
            when = t['due']
            if when:
                when = (
                    ('已到期 ' if when <= now.strftime('%Y-%m-%d %H:%M') else '')
                    + (label + when[10:] if when.startswith(day.isoformat()) else when[5:])
                    + ' · '
                )
            lines.append(when + summary(t))
    for key in cfg['sections']:
        section = brief.get(key) or {}
        if section.get('disabled'):
            continue
        if key == 'weather':
            daily = section.get('daily') or []
            forecast = next(
                (
                    d
                    for d in daily
                    if isinstance(d, dict) and str(d.get('fxDate') or d.get('date')) == day.isoformat()
                ),
                {},
            )
            if forecast:
                text = forecast.get('textDay') or forecast.get('text') or forecast.get('day') or ''
                hi = forecast.get('tempMax', forecast.get('max'))
                lo = forecast.get('tempMin', forecast.get('min'))
                if text or hi not in (None, ''):
                    tip = '，记得带伞' if '雨' in str(text) else ''
                    try:
                        if float(lo) <= 15:
                            tip += '，出门带件外套'
                    except (ValueError, TypeError):
                        pass
                    span = f' {lo} 至 {hi}°C' if lo not in (None, '') and hi not in (None, '') else ''
                    lines.append(f'{label}天气 · {text}{span}{tip}')
                    continue
            if section.get('text') and section.get('temp') not in (None, ''):
                lines.append(
                    f'当前天气 · {section["text"]} {section["temp"]}°C'
                    + ('，明日预报暂缺' if not morning else '')
                )
            else:
                lines.append('天气数据暂不可用')
        elif key == 'schedules':
            for kid in section.get('kids', [])[:4]:
                classes = kid.get('today_subjects' if morning else 'tomorrow_subjects', [])
                if classes:
                    lines.append(str(kid.get('name', '')) + label + '课表 · ' + '、'.join(classes)[:85])
        elif key == 'alarms':
            alarms = [x for x in section.get('items', []) if x.get('when') and x.get('kind') != 'timer']
            if alarms:
                lines.append('接下来的闹钟 · ' + '、'.join(str(a['when'])[:22] for a in alarms[:3]))
        elif key == 'checkins' and section.get('total'):
            lines.append('今日打卡 · %s/%s' % (section.get('done', 0), section['total']))
        elif key == 'countdowns':
            for item in section.get('items', [])[:2]:
                if item.get('days') is not None:
                    lines.append(f'{str(item.get("title") or "倒数日")[:30]} · {item["days"]} 天')
        elif key == 'messages' and section.get('unread'):
            lines.append('留言板 · %s 条未读' % section['unread'])
        elif key == 'health' and health:
            lines.append(health)
        elif key == 'news':
            lines.extend('资讯 · ' + str(n)[:85] for n in news[:3])
    if not lines:
        lines.append('暂无待提醒事项' if brief else '暂无本机待办，其他数据暂缺')
    return dict(
        slot=slot,
        title='早上好 · 晨报' if morning else '晚上好 · 晚报',
        at=now.isoformat(timespec='minutes'),
        lines=lines[:14],
    )
