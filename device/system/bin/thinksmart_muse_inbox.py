"""Local processing of a single, explicitly submitted Muse file. Never execute document text."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import thinksmart_muse_storage as ws
import thinksmart_muse_library as library
from thinksmart_muse_family import FamilyError, clean, deadline, dump, identifier

OCR_ROOT = Path('/opt/thinksmart/muse-ocr/usr')
IMAGES = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
TEXT = {'.txt', '.md', '.csv', '.log'}
LIMIT = 8 * 1024**2
LABELS = {'task': '加入任务', 'remind': '设置提醒', 'save': '仅保存'}


def normalize(text):
    text = unicodedata.normalize('NFKC', text)
    text = re.sub(r'[\x00-\x09\x0b-\x1f\u200b-\u200f\u202a-\u202e\ud800-\udfff]', ' ', text)
    return re.sub(r'(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])', '', text).strip()


def suggested_time(text, now):
    text = re.sub(r'(?<=\d)\s*:\s*(?=\d)', ':', text)
    dates = re.finditer(
        r'(?<!\d)(?:(20\d{2})[年./-]\s*)?(\d{1,2})\s*[月./-]\s*(\d{1,2})(?!\d)\s*[日号]?|(今天|明天|后天)', text
    )
    days = list(dates)
    for n, day in enumerate(days):
        # Never pair the issue date with a clock belonging to a later date.
        end = min(day.end() + 42, days[n + 1].start() if n + 1 < len(days) else len(text))
        clock = re.search(
            r'(上午|下午|晚上|中午|早上|凌晨)?\s*(?<!\d)([01]?\d|2[0-3])\s*'
            r'(?::\s*([0-5]\d)(?!\d)|[点时]\s*(半|[0-5]?\d)?(?!\s*\d)分?)',
            text[day.end():end],
        )
        if not clock:
            continue
        year, month, date, rel = day.groups()
        part, h, m, ch = clock.groups()
        hour = int(h)
        if (part in ('下午', '晚上') and 0 < hour < 12) or (part == '中午' and 0 < hour <= 2):
            hour += 12
        elif part == '凌晨' and hour == 12:
            hour = 0
        try:
            d = (
                (now + timedelta(days=['今天', '明天', '后天'].index(rel))).date()
                if rel
                else datetime(int(year or now.year), int(month), int(date)).date()
            )
            moment = now.replace(
                year=d.year,
                month=d.month,
                day=d.day,
                hour=hour,
                minute=int(m or (30 if ch == '半' else ch or 0)),
                second=0,
                microsecond=0,
            )
        except ValueError:
            continue
        if not rel and not year and moment <= now and (now - moment).days > 180:
            try:
                moment = moment.replace(year=now.year + 1)
            except ValueError:
                continue
        if moment > now:
            return moment.strftime('%Y-%m-%d %H:%M')
    return ''


def extract(title, text, now):
    text = normalize(text)
    category = '其他'
    for name, regex in [
        ('学校', '学校|研学|班级|家长|学生|作业|开学|校园'),
        ('票据', '订单|发票|收据|账单|报销'),
        ('出行', '航班|登机|车次|高铁|火车|酒店'),
        ('工作', '会议|开会|项目|培训'),
        ('生活', '物业|快递|缴费|通知|活动'),
    ]:
        if re.search(regex, title + '\n' + text):
            category = name
            break
    place = re.search(r'(?:集合地点|集合位置|地点|地址|会场|位置)\s*[:为]?\s*([^\n。;，,]{1,46})', text)
    if not place:
        place = re.search(r'(?:在|前往)([^\n，,。;]{2,32}?)(?:集合|签到|报到)', text)
    items = []
    for m in re.finditer(
        r'(?:需要携带|请携带|携带物品|准备物品|所需物品|物品清单|携带|请带上|带上|需带|请准备|材料清单|待办|物品)\s*[:为]?\s*([^\n。;]{1,240})',
        text,
    ):
        for raw in re.split(r'[,、和及]|(?:\s+与\s+)', m[1]):
            item = raw.strip(' .:！!·')
            if item and len(item) <= 72 and item not in items:
                items.append(item)
    return dict(
        category=category,
        due=suggested_time(text, now),
        place=place[1].strip() if place else '',
        items=items[:16],
        excerpt=text[:1800],
    )


def _tool(args, raw, deadline):
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'OMP_THREAD_LIMIT': '1', 'OMP_NUM_THREADS': '1'}
    if (OCR_ROOT / 'bin' / args[0]).exists():
        args[0] = str(OCR_ROOT / 'bin' / args[0])
        env.update(
            LD_LIBRARY_PATH=str(OCR_ROOT / 'lib/aarch64-linux-gnu'),
            TESSDATA_PREFIX=str(OCR_ROOT / 'share/tesseract-ocr/5/tessdata'),
        )
    timeout = min(14, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError()
    return subprocess.run(
        args,
        input=raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        timeout=timeout,
        check=True,
    ).stdout


def recognize(raw, ext):
    deadline = time.monotonic() + 22

    def ocr(data):
        return _tool(['tesseract', 'stdin', 'stdout', '-l', 'chi_sim', '--psm', '6'], data, deadline).decode(
            'utf8', 'replace'
        )

    if ext in TEXT:
        if b'\0' in raw:
            raise FamilyError('请使用 UTF-8 文本文件')
        try:
            return raw.decode('utf-8-sig')[:20000], '文本'
        except UnicodeError:
            raise FamilyError('请使用 UTF-8 文本文件') from None
    try:
        if ext == '.pdf':
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                text = _tool(['pdftotext', '-f', '1', '-l', '8', '-', '-'], raw, deadline).decode(
                    'utf8', 'replace'
                )
                if text.strip():
                    return text[:20000], 'PDF 文字 · 最多 8 页'
            pages = []
            for page in ('1', '2'):
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    img = _tool(
                        [
                            'pdftoppm',
                            '-scale-to',
                            '1200',
                            '-f',
                            page,
                            '-l',
                            page,
                            '-singlefile',
                            '-gray',
                            '-',
                        ],
                        raw,
                        deadline,
                    )
                    if img:
                        pages.append(ocr(img))
            return '\n'.join(pages)[:20000], '扫描件识别 · 最多 2 页'
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw), formats=['JPEG', 'PNG', 'WEBP', 'GIF']) as img:
            img.thumbnail((1900, 2200))
            norm = ImageOps.exif_transpose(img)
            if norm.mode in ('RGBA', 'LA') or (norm.mode == 'P' and 'transparency' in norm.info):
                rgba = norm.convert('RGBA')
                bg = Image.new('RGB', rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel('A'))
                norm = bg
            mono = norm.convert('L')
            if mono.width < 860 and mono.height < 1500:
                mono = mono.resize((mono.width * 2, mono.height * 2))
            mono = ImageOps.autocontrast(mono)
            if mono.resize((1, 1)).getpixel((0, 0)) < 100:
                mono = ImageOps.invert(mono)
            data = io.BytesIO()
            mono.save(data, 'PPM')
            return ocr(data.getvalue())[:20000], '图片识别'
    except (ImportError, OSError, subprocess.SubprocessError, ValueError):
        return '', '识别暂不可用'


def _folders(fs, folder):
    parts = ws._parts(folder)
    for i in range(len(parts)):
        name = '/'.join(parts[: i + 1])
        path = fs.path(name, new=True)
        try:
            fs.checked(path)
        except OSError as e:
            if e.errno != errno.ENOENT:
                raise
            fs._call('mkdir', path)
        if not stat.S_ISDIR(fs.checked(path).st_mode):
            raise FamilyError('归档目录与文件重名')


def _put(fs, name, data):
    p = fs.path(name, new=True)
    try:
        st = fs.checked(p)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise
        fs._stage(p, False, len(data), content=data)
        return
    if st.st_size == len(data) and stat.S_ISREG(st.st_mode):
        with fs._open(p, 'rb') as stream:
            if stream.read(len(data) + 1) == data:
                return
    raise FamilyError('目标文件已变更，原件未覆盖')


def archive(fs, req):
    if not stat.S_ISDIR(fs.checked(fs.root).st_mode):
        raise FamilyError('工作区不可用')
    title = req['title']
    name = req.get('attachment', '')
    if name:
        ws._parts(name)
    if req['folder']:
        ws._parts(req['folder'])
    ext = Path(name).suffix.lower()
    if 'attachment_sha256' in req:
        sha = req['attachment_sha256']
        if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', sha):
            raise FamilyError('原件校验不匹配')
    if 'attachment_bytes' in req:
        if type(req['attachment_bytes']) is not int or not 1 <= req['attachment_bytes'] <= LIMIT:
            raise FamilyError('文件长度不匹配')
    if 'attachment_url' in req:
        expected = req.get('attachment_bytes')
        if expected is not None:
            ws._number(expected, 1, LIMIT)
        raw = ws._download_card(req['attachment_url'], expected, limit=LIMIT)
    elif name:
        path = fs.path(name)
        st = fs.checked(path)
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= LIMIT:
            raise FamilyError('请选择 8 MiB 以内的文件')
        with fs._open(path, 'rb') as stream:
            raw = stream.read(st.st_size + 1)
        if len(raw) != st.st_size or st.st_mtime_ns != fs.checked(path).st_mtime_ns:
            raise FamilyError('文件正在变化，请稍后重试')
    else:
        ext = '.txt'
        raw = (title + '\n' + req['body']).encode()
    if not 0 < len(raw) <= LIMIT:
        raise FamilyError('文件为空或超过 8 MiB')
    digest = hashlib.sha256(raw).hexdigest()
    if 'attachment_sha256' in req and str(req['attachment_sha256']).lower() != digest:
        raise FamilyError('原件校验不匹配')
    if 'attachment_bytes' in req and len(raw) != req['attachment_bytes']:
        raise FamilyError('文件长度不匹配')
    preview = ''
    if not ext and raw.startswith(b'%PDF-'):
        ext = '.pdf'
    if not ext or ext in IMAGES:
        fmt, preview = fs._image_preview(raw)
        suffix = ws.CARD_IMAGES[fmt]
        if ext and ext != suffix and not (fmt == 'JPEG' and ext == '.jpeg'):
            raise FamilyError('图片格式不匹配')
        ext = suffix
    if ext not in IMAGES | TEXT | {'.pdf'}:
        raise FamilyError('支持图片、PDF 或 UTF-8 文本')
    if ext == '.pdf' and not raw.startswith(b'%PDF-'):
        raise FamilyError('PDF 文件格式不正确')
    text, method = recognize(raw, ext)
    if not text.strip():
        method = '未提取到文字，请对照原件手动填写'
    details = extract(title, text, datetime.fromisoformat(req['now']))
    folder = (
        req['folder'] + '/收件箱/' + details['category'] if req['folder'] else '收件箱/' + details['category']
    )
    stem = re.sub(r'[^\w\u3400-\u9fff-]+', '-', Path(name).stem or title).strip('-')[:30] or '通知'
    dest = folder + '/' + stem + '-' + digest[:14] + ext
    _folders(fs, folder)
    _put(fs, dest, raw)
    searchable = ext in TEXT or ext == '.pdf'
    if text.strip() and (ext in IMAGES or method.startswith('扫描件')):
        try:
            _put(fs, dest + '.txt', normalize(text).encode())
            searchable = True
        except (OSError, ws.StorageError, FamilyError):
            method += ' · 文字副本未保存'
    return dict(
        ok=True,
        title=title,
        path=dest,
        size=len(raw),
        digest=digest,
        method=method,
        preview=preview,
        searchable=searchable,
        **details,
    )


def _worker(mode, req):
    import logging
    import resource
    import fcntl

    logging.disable(logging.CRITICAL)
    resource.setrlimit(resource.RLIMIT_AS, (330 * 1024**2, 330 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (28, 30))
    os.nice(5)
    if mode == 'local':
        ws.LOCAL_ROOT.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(ws.LOCAL_ROOT, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return archive(ws.Files(ws.LOCAL_ROOT), req)
        finally:
            os.close(fd)
    cfg = ws._load()
    if mode != 'nas' or not cfg or req['revision'] != cfg['revision']:
        raise FamilyError('NAS 授权已变化')
    return archive(ws._connect(cfg['target']), req)


def process(source, req):
    if source == 'local':
        payload = (dump(dict(cmd='inbox-file', body=req)) + '\n').encode()
        if len(payload) > 24000:
            raise FamilyError('收件请求过长')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(60)
            s.connect(library.CTL)
            s.sendall(payload)
            with s.makefile('rb') as r:
                result = json.loads(r.readline(160000))
    else:
        with ws._lock():
            proc = subprocess.run(
                [ws.WORKER_PYTHON, '-I', '-B', str(Path(__file__).resolve()), 'nas'],
                input=dump(req).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=57,
                check=True,
            )
            result = json.loads(proc.stdout)
    if not result.get('ok'):
        raise FamilyError(result.get('error') or '原件归档未完成，请检查目录和连接')
    return result


def context(cfg):
    source, rev = library.binding(cfg['library_mode'])
    if not rev:
        raise FamilyError('请先授权 NAS 或切换知识库位置')
    return source, rev, cfg['folder'] if cfg['library'] else ''


def receive(st, p, now, *, processor=None):
    cfg = library.reconcile(st)
    source, rev, folder = context(cfg)
    req = dict(title=clean(p.get('title'), 60), now=now.isoformat(), revision=rev, folder=folder)
    for key in ('attachment', 'attachment_url', 'attachment_bytes', 'attachment_sha256'):
        if p.get(key) is not None:
            req[key] = p[key]
    if 'attachment' in req:
        ws._parts(req['attachment'])
    if 'attachment_url' not in req and 'attachment' not in req:
        if not isinstance(p.get('body'), str) or not p['body'].strip() or len(p['body']) > 1200:
            raise FamilyError('请提供通知文字或原件')
        req['body'] = p['body']
    loc = source if p.get('location') is None else p.get('location')
    if loc != source:
        raise FamilyError('收件位置与本屏设置不一致，请先核对知识库位置')
    if source == 'nas' and p.get('revision') is not None and p['revision'] != rev:
        raise FamilyError('请核对收件位置的 NAS 授权版本')
    if 'attachment_url' in req:
        url = req['attachment_url']
        if not isinstance(url, str) or not url or url in req['title'] or url in req.get('attachment', ''):
            raise FamilyError('请提供授权的临时 HTTPS 原件直链')
    elif 'attachment' in req:
        if source == 'nas' and p.get('revision') != rev:
            raise FamilyError('请核对原件的 NAS 授权版本')
    result = (processor or process)(source, req)
    preview = result.pop('preview', '')
    result.pop('ok', None)
    result.update(source=source, at=now.isoformat(timespec='minutes'), state='pending')
    with st.db() as c:
        if (source, rev, folder) != context(st.config(c)):
            raise FamilyError('位置已更改，请核对之前工作区的收件箱')
        rows = st.get(c, 'receipts', [])
        previous = next(
            (
                r
                for r in rows
                if r['digest'] == result['digest'] and r['source'] == source and r['path'] == result['path']
            ),
            None,
        )
        if not cfg['library']:
            st.put(c, 'receipt_binding', [source, rev])
        if previous and (previous.get('cid') or previous['state'] != 'pending'):
            return previous, {}, True
        result['id'] = previous['id'] if previous else identifier()
        st.put(c, 'receipts', [result] + [r for r in rows if r['id'] != result['id']][:29])
        if cfg['library']:
            st.put(c, 'refresh', True)
    lines = []
    if result['due']:
        lines.append('时间 · ' + result['due'])
    if result['place']:
        lines.append('地点 · ' + result['place'])
    if result['items']:
        lines.append('准备 · ' + '、'.join(result['items'])[:230])
    if not lines and result['excerpt']:
        lines.append(result['excerpt'][:220])
    lines.append(result['method'] + ' · 请核对后确认')
    card = dict(
        title=req['title'],
        body='\n'.join(lines),
        badge='收件箱 · ' + result['category'],
        popup=True,
        speak=False,
        attachment=dict(path=result['path'], location=source, size=result['size']),
        actions=[
            dict(id='mi_' + k + '_' + result['id'], label=v, dismiss_only=True) for k, v in LABELS.items()
        ],
    )
    if preview:
        card['preview_jpeg'] = preview
    return result, card, False


def set_card(st, rid, cid):
    with st.db() as c:
        rows = st.get(c, 'receipts', [])
        for r in rows:
            if r['id'] == rid:
                r['cid'] = cid
        st.put(c, 'receipts', rows)


def listing(st):
    library.reconcile(st)
    with st.db() as c:
        return [
            {k: v for k, v in row.items() if k not in ('digest', 'cid')} for row in st.get(c, 'receipts', [])
        ]


def confirm(st, p, now):
    rid = clean(p.get('id'), 16)
    mode = p.get('mode')
    if not re.fullmatch('[0-9a-f]{16}', rid) or mode not in ('save', 'task', 'remind'):
        raise FamilyError('无效的收件操作')
    library.reconcile(st)
    with st.db() as c:
        rows = st.get(c, 'receipts', [])
        row = next((r for r in rows if r['id'] == rid), None)
        if not row:
            raise FamilyError('记录已过期或资料位置已变化')
        if row['state'] != 'pending':
            return row
        if mode == 'save':
            row['state'] = 'save'
            st.put(c, 'receipts', rows)
            return row
        title = clean(p.get('title'), 60)
        due = deadline(p.get('due', ''))
        if mode == 'remind' and not due:
            raise FamilyError('请填写提醒日期和时间')
        if due and due <= now.strftime('%Y-%m-%d %H:%M'):
            raise FamilyError('请核对未来的日期和时间')
        args = dict(
            action='create',
            title=title,
            items=p.get('items') or [title],
            due=due,
            pinned=mode == 'task',
            request_id='receipt-' + rid,
        )
        task, _ = st.change(args, transaction=c)
        row.update(
            state=mode, task_id=task['id'], title=task['title'], due=task['due'],
            items=[item['text'] for item in task['items']],
        )
        st.put(c, 'receipts', rows)
        return row


if __name__ == '__main__':
    try:
        response = _worker(sys.argv[1], json.load(sys.stdin))
    except (FamilyError, ws.StorageError) as exc:
        response = dict(ok=False, error=str(exc))
    except Exception:
        response = dict(ok=False, error='归档失败，请检查原件、目录或网络')
    print(dump(response))
