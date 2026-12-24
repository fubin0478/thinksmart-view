"""Bounded per-display text indexing. No traversal outside an opted-in workspace folder."""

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
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import thinksmart_muse_storage as ws
from thinksmart_muse_family import FamilyError, source_key, dump, clean

MAX_FILES = 100
MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 60000
INDEX_LIMIT = 2_000_000
CTL = '/run/thinksmart-muse-ctl.sock'


class FolderMissing(FamilyError):
    """The workspace answers, but the chosen folder is not in it."""


def resolve(mode, nas_revision):
    if mode not in ('auto', 'local', 'nas'):
        raise FamilyError('请选择自动、本机或 NAS')
    if mode == 'local' or (mode == 'auto' and not nas_revision):
        return 'local', 'local'
    return 'nas', nas_revision


def binding(mode='auto'):
    # Authorization, not a reachability probe, defines the root. A network
    # failure must never make a different directory look like the same library.
    if mode == 'local':
        return 'local', 'local'
    return resolve(mode, ws._load().get('revision', ''))


def reconcile(store, *, previous_default_revision=None):
    if not store.path.exists():
        return store.settings()
    with store.db() as c:
        cfg = store.config(c)
        if not cfg['library']:
            # Standalone inbox receipts follow the authorized workspace even
            # when the document index is disabled. Never move original files.
            rows = store.get(c, 'receipts', [])
            if rows:
                source, rev = binding(cfg['library_mode'])
                old = store.get(c, 'receipt_binding')
                same_root = (source == 'nas' and rev and previous_default_revision
                             and old == ['nas', previous_default_revision])
                if not rev or any(r.get('source') != source for r in rows) or (
                    old and old != [source, rev] and not same_root
                ):
                    store.put(c, 'receipts', [])
                if old != [source, rev]:
                    store.put(c, 'receipt_binding', [source, rev])
            return cfg
        source, revision = binding(cfg['library_mode'])
        if (source, revision) == source_key(cfg)[1:3]:
            return cfg
        if (
            source == 'nas'
            and revision
            and cfg['source'] == source
            and cfg['revision'] == previous_default_revision
        ):
            # Only the ordinary file default changed. The authorized root is unchanged.
            cfg['revision'] = revision
        else:
            store.clear_docs(c)
            if revision:
                cfg.update(source=source, revision=revision, cloud=False)
                store.put(c, 'refresh', True)
            else:
                # Explicit NAS never falls through to the local directory.
                cfg.update(library=False, cloud=False, source='', revision='')
        store.put(c, 'settings', cfg)
        return cfg


def extract(raw, ext):
    if ext == '.pdf':
        pdf_zip = str(Path(__file__).with_name('thinksmart_pdf_vendor.zip'))
        if pdf_zip not in sys.path:
            sys.path.insert(0, pdf_zip)
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw), strict=False)
        if reader.is_encrypted:
            return [], '加密 PDF'
        pages = (page.extract_text() for page in reader.pages[:40])
        partial = len(reader.pages) > 40
    else:
        raw_lines = raw.decode('utf-8-sig').splitlines()
        non_empty = [(n, ' '.join((line or '').replace('\x00', ' ').split())) for n, line in enumerate(raw_lines, 1)]
        non_empty = [(n, t) for n, t in non_empty if t]
        if len(non_empty) > 600:
            # Pack dense text files (>600 lines) into ~360-char windows instead of truncating at line 600.
            out, size, partial = [], 0, False
            buf, buf_line = '', 0
            for n, text in non_empty:
                if size >= MAX_TEXT:
                    partial = True
                    break
                if size + len(text) > MAX_TEXT:
                    partial = True
                    text = text[: MAX_TEXT - size]
                size += len(text)
                if not buf:
                    buf, buf_line = text, n
                elif len(buf) + 1 + len(text) <= 360:
                    buf = buf + ' ' + text
                else:
                    for start in range(0, len(buf), 360):
                        out.append([buf_line, buf[start : start + 390]])
                        if len(out) >= 600:
                            return out, '部分索引'
                    buf, buf_line = text, n
            if buf and len(out) < 600:
                for start in range(0, len(buf), 360):
                    out.append([buf_line, buf[start : start + 390]])
                    if len(out) >= 600:
                        return out, '部分索引'
            return out, ('部分索引' if partial else '') if out else '无文字层或空文档'
        pages = raw_lines
        partial = False
    out, size = [], 0
    for n, page in enumerate(pages, 1):
        text = ' '.join((page or '').replace('\x00', ' ').split())
        if not text:
            continue
        if size + len(text) > MAX_TEXT:
            partial = True
        text = text[: MAX_TEXT - size]
        # Keep adjacent snippets small enough to return a page or line reference.
        for start in range(0, len(text), 360):
            out.append([n, text[start : start + 390]])
            if len(out) >= 600:
                return out, '部分索引'
        size += len(text)
        if size >= MAX_TEXT:
            break
    return out, ('部分索引' if partial else '') if out else '无文字层或空文档'


def make_folder(fs, folder):
    """Create the chosen folder (and the ones above it) inside the workspace. Existing ones stay as they are."""
    parts = folder.split('/')
    for n in range(1, len(parts) + 1):
        target = fs.path('/'.join(parts[:n]), new=True)
        try:
            fs.checked(target)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise
            fs._call('mkdir', target)


def scan_files(fs, folder, known, make=False):
    ws._parts(folder)
    if any(p.startswith('.') for p in folder.split('/')):
        raise FamilyError('请选择非隐藏目录')
    if not stat.S_ISDIR(fs.checked(fs.root).st_mode):
        raise FamilyError('工作区根目录无效')
    if make:
        make_folder(fs, folder)
    try:
        top = fs.checked(fs.path(folder))
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise FolderMissing() from None
        raise
    if not stat.S_ISDIR(top.st_mode):
        raise FamilyError('这个名字是一个文件，请填文件夹')
    stack, updates, keep, skipped = [(folder, 0)], [], [], []
    count = size = 0
    partial = False
    while stack:
        parent, depth = stack.pop()
        for name in sorted(fs._children(fs.path(parent))):
            if name.startswith('.'):
                continue
            count += 1
            if count > 500 or len(updates) + len(keep) >= MAX_FILES:
                partial = True
                stack.clear()
                break
            path = parent + '/' + name
            try:
                actual = fs.path(path)
                meta = fs.checked(actual)
            except (OSError, ws.StorageError):
                skipped.append([name[:70], '无法读取'])
                continue
            if stat.S_ISDIR(meta.st_mode):
                if depth < 4:
                    stack.append((path, depth + 1))
                else:
                    partial = True
                continue
            ext = Path(name).suffix.lower()
            if ext not in ('.txt', '.md', '.pdf', '.csv', '.log'):
                skipped.append([name[:70], '暂不支持此格式'])
                continue
            if not 0 < meta.st_size <= MAX_BYTES:
                skipped.append([name[:70], '空文件或超过 8 MiB'])
                continue
            tag = hashlib.sha256(
                f'{path}:{meta.st_size}:{meta.st_mtime_ns}:{meta.st_ctime_ns}'.encode()
            ).hexdigest()[:32]
            if tag in known:
                keep.append(tag)
                continue
            try:
                with fs._open(actual, 'rb') as src:
                    raw = src.read(meta.st_size + 1)
                if len(raw) != meta.st_size or fs.checked(actual).st_mtime_ns != meta.st_mtime_ns:
                    raise ValueError('changed')
                snippets, note = extract(raw, ext)
            except (OSError, ValueError, UnicodeError, ImportError):
                snippets, note = [], '格式或编码无法读取'
            except Exception:
                snippets, note = [], '文档解析失败'
            if note:
                skipped.append([name[:70], note])
            if snippets:
                doc = dict(
                    path=path, tag=tag, modified=int(meta.st_mtime), snippets=snippets, partial=bool(note)
                )
                size += len(dump(doc).encode())
                if size > INDEX_LIMIT:
                    partial = True
                    stack.clear()
                    break
                updates.append(doc)
    return dict(
        ok=True, updates=updates, keep=keep, skipped=skipped[:10], ignored=len(skipped), partial=partial
    )


def _worker(mode, req):
    import resource
    import logging

    logging.disable(logging.CRITICAL)
    resource.setrlimit(resource.RLIMIT_AS, (300 * 1024**2, 300 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (15, 16))
    os.nice(5)
    if mode == 'local':
        if not ws.LOCAL_ROOT.exists():
            if req.get('make') is True:
                ws.LOCAL_ROOT.mkdir(mode=0o700, exist_ok=True)
            else:
                raise FolderMissing()
        fs = ws.Files(ws.LOCAL_ROOT)
    elif mode == 'nas':
        cfg = ws._load()
        if not cfg or cfg['revision'] != req['revision']:
            raise FamilyError('NAS 授权已变更')
        fs = ws._connect(cfg['target'])
    else:
        raise FamilyError('资料来源无效')
    return scan_files(fs, req['folder'], req.get('known', []), req.get('make') is True)


def local_read(req):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(44)
        s.connect(CTL)
        s.sendall((dump(dict(cmd='library-scan', body=req)) + '\n').encode())
        with s.makefile('rb') as r:
            return json.loads(r.readline(INDEX_LIMIT + 150000))


def read_files(cfg, known):
    req = dict(folder=cfg['folder'], known=known, revision=cfg['revision'])
    if cfg.get('make'):
        req['make'] = True
    if cfg['source'] == 'local':
        result = local_read(req)
    else:
        with ws._lock():
            if binding(cfg['library_mode']) != source_key(cfg)[1:3]:
                raise FamilyError('工作区授权已变更')
            proc = subprocess.run(
                [ws.WORKER_PYTHON, '-I', '-B', str(Path(__file__).resolve()), 'nas'],
                input=dump(req).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=36,
            )
            result = json.loads(proc.stdout)
    if not result.get('ok'):
        if result.get('missing'):
            raise FolderMissing(
                f"{'NAS ' if cfg['source'] == 'nas' else '本机'}里还没有「{cfg['folder']}」文件夹，"
                '到网页后台「Muse 云电脑 → 家庭与文件」里可以新建'
            )
        raise FamilyError(clean(result.get('error') or '目录不可读，请检查授权、资料子目录或网络', 200))
    return result


def check_binding(store, cfg):
    if not cfg['library']:
        raise FamilyError('先到后台「Muse 云电脑 → 家庭与文件」里打开「让 Muse 能搜家里的资料」，选好文件夹')
    if binding(cfg['library_mode']) != source_key(cfg)[1:3]:
        reconcile(store)
        raise FamilyError('知识库位置已变化，请刷新后重新检索')


def refresh(store, *, reader=read_files):
    with store.db() as c:
        cfg = store.config(c)
        gen = store.get(c, 'generation', '')
        tags = [x[0] for x in c.execute('SELECT tag FROM docs')]
        if store.get(c, 'make_folder', False):
            cfg['make'] = True      # asked for in the admin, once
            store.put(c, 'make_folder', False)
        store.put(c, 'refresh', False)
    check_binding(store, cfg)
    try:
        data = reader(cfg, tags)
    except (OSError, ValueError, subprocess.SubprocessError, ws.StorageError) as exc:
        # Our own errors say what is wrong (folder missing, NAS not found, access denied). Others stay general.
        why = str(exc) if isinstance(exc, (FamilyError, ws.StorageError)) else '资料源不可用，请检查目录或网络'
        with store.db() as c:
            if gen == store.get(c, 'generation', ''):
                scan = dict(error=why, at=int(time.time()))
                if isinstance(exc, FolderMissing):
                    scan['missing'] = True
                store.put(c, 'scan', scan)
        raise (exc if isinstance(exc, FamilyError) else FamilyError(why)) from None
    check_binding(store, cfg)
    with store.db() as c:
        if gen != store.get(c, 'generation', '') or source_key(cfg) != source_key(store.config(c)):
            raise FamilyError('索引设置已变更，请刷新')
        keep = set(data['keep'])
        c.executemany('DELETE FROM docs WHERE tag=?', [(tag,) for tag in tags if tag not in keep])
        size = c.execute('SELECT coalesce(sum(length(cast(data AS BLOB))),0) FROM docs').fetchone()[0]
        changed = 0
        for doc in data['updates']:
            value = dump(doc)
            doc_bytes = len(value.encode())
            if size + doc_bytes > INDEX_LIMIT:
                data['partial'] = True
                continue
            size += doc_bytes
            c.execute('INSERT OR REPLACE INTO docs VALUES(?,?,?)', (doc['path'], doc['tag'], value))
            changed += 1
        info = dict(
            at=int(time.time()),
            count=c.execute('SELECT count(*) FROM docs').fetchone()[0],
            changed=changed,
            partial=data['partial'],
            skipped=data['skipped'],
            ignored=data['ignored'],
        )
        store.put(c, 'scan', info)
        return info


def tokens(query):
    target = re.sub(
        r'请问|一下|什么时候|几点|需要|什么|哪些|还有|怎么|是否|哪里|多少|时间|[的了要吗呢啊我请帮找查在去是和有把给]',
        ' ',
        query.casefold(),
    )
    terms = set()
    for word in re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', target):
        if len(word) <= 2 or word.isascii():
            terms.add(word)
        else:
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def search(store, query, *, cloud=False, tag='', page=0):
    cfg = store.settings()
    check_binding(store, cfg)
    query = clean(query, 100, True)
    if not query and not tag:
        raise FamilyError('请输入文件名或资料关键词')
    terms = tokens(query)
    if not terms and not tag:
        terms = {query.casefold()}
    with store.db() as c:
        live = store.config(c)
        scan = store.get(c, 'scan', {})
        if source_key(live) != source_key(cfg) or not scan or scan.get('error'):
            raise FamilyError(scan.get('error') or '请等待资料源完成同步')
        if cloud and not live['cloud']:
            raise FamilyError('知识库仅限本机检索，未允许向 Muse 发送摘录')
        rows = list(c.execute('SELECT data FROM docs'))
    hits = []
    for row in rows:
        doc = json.loads(row[0])
        if tag and doc['tag'] != tag:
            continue
        name = Path(doc['path']).name
        title = name.casefold()
        title_all = bool(terms) and all(t in title for t in terms)
        doc_hits = []
        for number, content in doc['snippets']:
            if tag and page and number != page:
                continue
            body = content.casefold()
            matches = sum(t in body for t in terms)
            score = 5 * matches + sum(t in title for t in terms)
            if query and query.casefold() in body:
                score += 20
            if not tag and (not score or (not matches and query.casefold() not in title and not title_all)):
                continue
            doc_hits.append(
                dict(
                    score=score,
                    file=doc['path'],
                    page=number,
                    unit='页' if title.endswith('.pdf') else '行',
                    text=content,
                    tag=doc['tag'],
                    modified=doc['modified'],
                    partial=doc.get('partial', False),
                )
            )
        if not tag and len(doc_hits) > 3:
            doc_hits.sort(key=lambda x: (-x['score'], x['page']))
            doc_hits = doc_hits[:3]
        hits.extend(doc_hits)
    if not tag:
        hits.sort(key=lambda x: (-x['score'], -x['modified']))
    return hits[: (5 if cloud else 12)]


def validate_news_url(url):
    from urllib.parse import urlsplit

    uri = urlsplit(url)
    if (
        uri.scheme != 'https'
        or not uri.hostname
        or uri.username is not None
        or uri.port not in (443, None)
        or uri.query
        or uri.fragment
        or '%' in uri.netloc
        or not re.fullmatch(r'[a-zA-Z0-9.-]+', uri.hostname)
        or '.' not in uri.hostname
    ):
        raise FamilyError('请输入公开 HTTPS 订阅地址')
    return uri


def news(url):
    """Optional single public HTTPS feed. No redirects, proxies, credentials or cookies."""
    import http.client
    import ipaddress
    import xml.etree.ElementTree as tree

    uri = validate_news_url(url)
    addresses = socket.getaddrinfo(uri.hostname, 443, type=socket.SOCK_STREAM)
    for _, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or (ip.version == 6 and (ip not in ipaddress.ip_network('2000::/3') or ip.sixtofour or ip.teredo))
        ):
            raise FamilyError('仅可使用公网订阅源')

    def pinned(address, timeout, source_address=None):
        for af, kind, proto, _, dest in addresses[:3]:
            sock = socket.socket(af, kind, proto)
            try:
                sock.settimeout(timeout)
                sock.connect(dest)
                return sock
            except OSError:
                sock.close()
        raise FamilyError('无法连接订阅源')

    conn = http.client.HTTPSConnection(uri.hostname, 443, timeout=4)
    conn._create_connection = pinned
    with contextlib.closing(conn):
        conn.request('GET', uri.path or '/', headers={'Accept-Encoding': 'identity', 'Connection': 'close'})
        with conn.getresponse() as resp:
            if resp.status != 200:
                raise FamilyError('订阅源暂不可用')
            raw = resp.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024 or b'<!' + b'DOCTYPE' in raw.upper() or b'\0' in raw:
        raise FamilyError('不支持此订阅格式')
    root = tree.fromstring(raw.decode('utf-8-sig'))
    titles = []
    for node in root.iter():
        if node.tag.split('}')[-1] in ('item', 'entry'):
            for child in node:
                if child.tag.split('}')[-1] == 'title' and child.text:
                    title = ' '.join(re.sub(r'<[^>]+>', '', child.text).split())[:85]
                    if title and title not in titles:
                        titles.append(title)
        if len(titles) == 3:
            break
    return titles or ['订阅源暂无标题']


if __name__ == '__main__':
    try:
        reply = _worker(sys.argv[1], json.load(sys.stdin))
    except FolderMissing:
        reply = dict(ok=False, missing=True)
    except Exception as exc:
        # Fixed sentences only: never a path, an account or an address.
        reply = dict(ok=False, error=str(exc) if isinstance(exc, FamilyError) else ws._error(exc))
    print(dump(reply))
