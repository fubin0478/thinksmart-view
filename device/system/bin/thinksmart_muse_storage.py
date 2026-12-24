"""Device-local Muse workspace. Only the admin can choose an SMB root.

The client brokers NAS I/O. Local I/O stays in the unprivileged SDK process
and its existing quota. No SMB imports, probes or background tasks on startup.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import errno
import fcntl
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

CONFIG = Path('/home/ubuntu/.config/thinksmart-client/muse_storage.json')
WORKER_PYTHON = '/opt/thinksmart-addons/venv/bin/python'
LOCAL_ROOT = Path('/home/musegadget/workspace')
RESERVE = 8 * 1024 * 1024
CHUNK = 24 * 1024
READ = {'status', 'list', 'search', 'read', 'stat', 'card_preview'}
WRITE = {'card_fetch', 'mkdir', 'write', 'append', 'copy', 'move', 'rename', 'delete'}
LAN = tuple(ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


class StorageError(Exception):
    """Only these messages may be surfaced to the caller."""


CARD_MAX = 16 * 1024**2
CARD_IMAGES = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp', 'GIF': '.gif'}


def _card_socket(address, timeout, source_address=None):
    """Connect to the exact public address checked here. TLS still uses the original host."""
    host, port = address
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _, _, _, _, dest in infos:
        ip = ipaddress.ip_address(dest[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or
                (ip.version == 6 and (ip not in ipaddress.ip_network('2000::/3') or ip.sixtofour or ip.teredo))):
            raise StorageError('下载地址必须是公网 HTTPS 直链')
    for family, kind, proto, _, dest in infos[:4]:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(dest)
            return sock
        except OSError:
            sock.close()
    raise StorageError('下载连接失败，请检查链接及网络')


def _download_card(url, expected, *, limit=CARD_MAX):
    """No proxy, credentials, cookies, referrer, user-controlled headers or URL in diagnostics."""
    import http.client
    import time
    from urllib.parse import urljoin, urlsplit
    limit = min(limit, CARD_MAX)
    deadline = time.monotonic() + 20
    try:
        for _ in range(4):
            if (not isinstance(url, str) or not 1 <= len(url) <= 8192 or
                    re.search(r'[^\x21-\x7e]|[\\#]', url)):
                raise StorageError('下载链接无效，请使用临时 HTTPS 直链')
            uri = urlsplit(url)
            if (uri.scheme != 'https' or not uri.hostname or uri.port not in (None, 443)
                    or uri.username is not None or '%' in uri.netloc
                    or uri.hostname.rstrip('.').endswith(('.local', '.localhost', '.internal', '.home.arpa'))
                    or '.' not in uri.hostname and ':' not in uri.hostname):
                raise StorageError('下载地址必须是公网 HTTPS 直链')
            if time.monotonic() >= deadline:
                raise StorageError('下载超时')
            conn = http.client.HTTPSConnection(uri.hostname, 443, timeout=5)
            conn._create_connection = _card_socket
            with contextlib.closing(conn):
                path = (uri.path or '/') + ('?' + uri.query if uri.query else '')
                conn.request('GET', path, headers={'Connection': 'close', 'Accept-Encoding': 'identity'})
                with conn.getresponse() as resp:
                    if resp.status in (301, 302, 303, 307, 308) and resp.getheader('Location'):
                        url = urljoin(url, resp.getheader('Location'))
                        continue
                    if (resp.status != 200 or resp.getheader('Content-Range') or
                            resp.getheader('Content-Encoding', 'identity').lower() != 'identity' or
                            resp.headers.get_content_type() in ('text/html', 'application/xhtml+xml')):
                        raise StorageError('下载失败，请使用无需登录且未过期的文件直链')
                    length = resp.getheader('Content-Length')
                    if length is not None:
                        if not length.isdecimal() or resp.chunked or not 0 < int(length) <= limit:
                            raise StorageError('下载文件为空、过大或长度无效')
                        if expected is not None and expected != int(length):
                            raise StorageError('附件长度与原件不符')
                        expected = int(length)
                    if expected is None and not resp.chunked:
                        raise StorageError('无法核对下载长度，请提供原件精确字节数')
                    buf = bytearray()
                    while chunk := resp.read1(min(64 * 1024, limit - len(buf) + 1)):
                        if time.monotonic() >= deadline:
                            raise StorageError('下载超时')
                        if len(buf) + len(chunk) > limit:
                            raise StorageError('下载文件大小超过本次接收限制')
                        buf.extend(chunk)
                    if not buf or (expected is not None and len(buf) != expected):
                        raise StorageError('附件长度与原件不符')
                    if bytes(buf[:256]).lstrip().lower().startswith((b'<!doctype html', b'<html')):
                        raise StorageError('下载内容为网页，请提供文件直链')
                    return bytes(buf)
        raise StorageError('下载重定向过多，请使用文件直链')
    except (OSError, ValueError, http.client.HTTPException):
        raise StorageError('下载失败，请检查临时 HTTPS 直链、网络和文件长度') from None



def _parts(path, *, root=False):
    if path == '' and root:
        return []
    if not isinstance(path, str) or len(path) > 1024 or re.search(r'[\ud800-\udfff]', path):
        raise StorageError('请使用文件夹内的相对路径')
    parts = path.split('/')
    if len(parts) > 48 or any(
        not s or len(s.encode('utf-8')) > 255 or s.endswith(('.', ' ')) or
        re.search(r'[\x00-\x1f\x7f\\:*?"<>|]', s) for s in parts
    ):
        raise StorageError('路径无效，请用 / 分隔，不能包含空段、点目录或特殊字符')
    return parts


def _number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise StorageError(f'参数需为 {low} 至 {high} 的整数')
    return value


def _target(d):
    if not isinstance(d, dict):
        raise StorageError('请填写 NAS 连接信息')
    host = d.get('host')
    if not isinstance(host, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', host):
        raise StorageError('请填写局域网 IPv4 地址或主机名')
    share = d.get('share')
    if (len(_parts(share)) != 1
            or share.upper() in ('IPC$', 'ADMIN$', 'PRINT$')
            or re.fullmatch(r'[A-Za-z]\$', share)):
        raise StorageError('请填写单个文件共享名')
    folder = d.get('folder', '')
    _parts(folder, root=True)
    for key in ('username', 'password'):
        s = d.get(key)
        if not isinstance(s, str) or not s or len(s) > 512 or '\x00' in s:
            raise StorageError('请填写 NAS 专用账号和密码')
    return dict(host=host, port=_number(d.get('port', 445), 1, 65535), share=share,
                folder=folder, username=d['username'], password=d['password'])


def _address(host):
    try:
        ip = ipaddress.IPv4Address(socket.gethostbyname(host))
    except (OSError, UnicodeError):
        raise StorageError('找不到 NAS，请检查本机网络和主机名') from None
    if not any(ip in network for network in LAN):
        raise StorageError('仅允许使用本地局域网内的 NAS')
    return str(ip)


def _public(config):
    target = config.get('target')
    return dict(configured=bool(target), default=config.get('default', 'local'),
                revision=config.get('revision', 'local'), device=socket.gethostname(),
                nas={k: target[k] for k in ('host', 'port', 'share', 'folder')} if target else None)


def _load():
    try:
        fd = os.open(CONFIG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    try:
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError()
            cfg = json.loads(f.read(16384))
        if cfg['default'] not in ('nas', 'local') or not re.fullmatch('[0-9a-f]{32}', cfg['revision']):
            raise ValueError()
        cfg['target'] = _target(cfg['target'])
        return cfg
    except (ValueError, KeyError, TypeError, StorageError):
        raise StorageError('NAS 配置损坏或权限错误，请解除后重新授权') from None


@contextlib.contextmanager
def _lock(*, shared: bool = False):
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(CONFIG.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        op = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
        deadline = time.monotonic() + 1.5
        while True:
            try:
                fcntl.flock(fd, op)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StorageError('存储操作进行中，请稍后重试') from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _save(config):
    config['revision'] = secrets.token_hex(16)
    fd, tmp = tempfile.mkstemp(prefix='.muse-storage-', dir=CONFIG.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(config, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _error(exc, changing=False):
    if isinstance(exc, StorageError):
        return str(exc)
    if isinstance(exc, UnicodeError):
        return '文本编码无效，请使用 base64'
    status = getattr(exc, 'ntstatus', None) or getattr(exc, 'status', None)
    if status in (0xc0000022, 0xc000006d, 0xc000006a, 0xc0000071, 0xc0000072, 0xc0000234):
        return '拒绝访问，请检查账号、密码和目录权限'
    if status == 0xc00000cc:
        return '共享不存在，请检查共享名'
    if status in (0xc000007f, 0xc0000044):
        return 'NAS 空间不足或配额已满'
    if isinstance(exc, OSError):
        msg = {errno.ENOENT: '文件、共享或目录不存在', errno.EEXIST: '目标已存在',
               errno.ENOSPC: '存储空间不足', errno.EDQUOT: '存储配额已满',
               errno.EAGAIN: '存储操作进行中，请稍后重试', errno.EWOULDBLOCK: '存储操作进行中，请稍后重试',
               errno.EACCES: '拒绝访问，请检查账号和文件夹权限', errno.EPERM: '没有操作权限',
               errno.ENOTEMPTY: '目录非空', errno.ENOTDIR: '路径不是目录',
               errno.EISDIR: '请选择文件', errno.EROFS: '此位置只读'}.get(exc.errno)
        if msg:
            return msg
    if type(exc).__name__ in ('SMBAuthenticationError', 'LogonFailure', 'AccessDenied'):
        return '认证或授权失败，请检查账号、密码及目录权限'
    if changing:
        return '连接中断或操作失败，保存结果待核对。请查看原位置，勿自动重试'
    return '存储暂时不可用，请检查连接和路径后重试'


class Files:
    """Same relative-path policy for the SDK home and a single SMB tree."""

    def __init__(self, root, smb=None, options=None):
        self.root = str(root)
        self.smb = smb
        self.options = options or {}
        self.sep = '\\' if smb else '/'

    def _call(self, name, *args):
        if self.smb:
            return getattr(self.smb, name)(*args, **self.options)
        return getattr(os, name)(*args)

    @staticmethod
    def _check(st):
        if (getattr(st, 'st_file_attributes', 0) & 0x400 or
                not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)) or
                (stat.S_ISREG(st.st_mode) and st.st_nlink > 1)):
            raise StorageError('工作区不允许链接、重解析点或特殊文件')
        return st

    def checked(self, name):
        return self._check(self._call('lstat', name))

    def path(self, relative, *, root=False, new=False):
        parts = _parts(relative, root=root)
        cur = self.root
        for idx, part in enumerate(parts):
            cur += self.sep + part
            try:
                self.checked(cur)
            except OSError as exc:
                if not (new and idx == len(parts) - 1 and exc.errno == errno.ENOENT):
                    raise
        return cur

    def capacity(self):
        if not self.smb:
            usage = shutil.disk_usage(self.root)
            return dict(total_bytes=usage.total, avail_bytes=usage.free)
        try:
            v = self._call('stat_volume', self.root)
            if 0 <= v.caller_available_size <= v.total_size and v.total_size > 0:
                return dict(total_bytes=v.total_size, avail_bytes=v.caller_available_size)
        except Exception:
            pass
        return dict(total_bytes=None, avail_bytes=None)

    def _open(self, path, mode):
        if self.smb:
            return self._call('open_file', path, mode)
        return open(path, mode, opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600))

    def _space(self, size):
        if not self.smb and shutil.disk_usage(self.root).free < size + RESERVE:
            raise StorageError('本机空间不足，需为 Muse 消息保留 8 MiB')

    def _stage(self, dest, overwrite, size, *, content=None, src=None):
        self._space(size)
        tmp = dest.rsplit(self.sep, 1)[0] + self.sep + '.muse-' + secrets.token_hex(16) + '.part'
        stream = self._open(tmp, 'xb')
        try:
            # Let capable servers copy large files without sending the file
            # through the display. Bound the vendor client's chunk table.
            copied = False
            if self.smb and src and 1024**2 <= size <= 2 * 1024**3:
                stream.close()
                try:
                    self._call('copyfile', src, tmp)
                    copied = True
                except Exception as exc:
                    st_cp = getattr(exc, 'ntstatus', None) or getattr(exc, 'status', None)
                    if st_cp not in (0xc0000002, 0xc0000010, 0xc00000bb, 0xc000000d) and type(exc).__name__ != 'SMBUnsupportedFeature':
                        raise
                    stream = self._open(tmp, 'wb')
            if not copied:
                with stream as out:
                    if src is not None:
                        with self._open(src, 'rb') as inp:
                            shutil.copyfileobj(inp, out, length=256 * 1024)
                    else:
                        out.write(content)
                    out.flush()
                    if not self.smb:
                        os.fsync(out.fileno())
            if self.checked(tmp).st_size != size:
                raise StorageError('文件长度校验失败，未替换原文件')
            self._move(tmp, dest, overwrite)
        except Exception:
            with contextlib.suppress(Exception):
                self._call('remove', tmp)
            raise

    def _move(self, src, dst, overwrite):
        if not self.smb:
            if not overwrite:
                if not os.path.isdir(src):
                    try:
                        os.link(src, dst)
                    except FileExistsError:
                        raise StorageError('目标已存在') from None
                    except OSError:
                        if os.path.lexists(dst):
                            raise StorageError('目标已存在') from None
                        self._call('rename', src, dst)
                    else:
                        self._call('remove', src)
                    return
                if os.path.lexists(dst):
                    raise StorageError('目标已存在')
            self._call('replace' if overwrite else 'rename', src, dst)
            return
        # smbclient.replace probes the destination with FILE_EXECUTE, which
        # fails on ordinary non-executable documents. We already validated the
        # two paths in one non-DFS tree. Ask SMB to rename in a single step.
        from smbclient._io import SMBFileTransaction, SMBRawIO, set_info
        from smbprotocol.file_info import FileRenameInformation
        from smbprotocol.open import CreateOptions, FilePipePrinterAccessMask
        if not all(p.startswith(self.root + self.sep) for p in (src, dst)):
            raise StorageError('禁止跨目录授权范围移动')
        with SMBRawIO(src, mode='r', share_access='rwd', **self.options,
                      desired_access=FilePipePrinterAccessMask.DELETE,
                      create_options=CreateOptions.FILE_OPEN_REPARSE_POINT) as raw:
            if raw.fd.tree_connect.is_dfs_share:
                raise StorageError('不支持 DFS 重定向共享')
            info = FileRenameInformation()
            info['replace_if_exists'] = overwrite
            info['file_name'] = dst.split(self.sep, 4)[4]
            with SMBFileTransaction(raw) as tx:
                set_info(tx, info)

    def _children(self, path):
        with self._call('scandir', path) as entries:
            for entry in entries:
                yield entry.name

    def _list(self, path, search, offset, limit):
        items = []
        seen = skipped = 0
        root_p = self.path(path, root=True)
        stack = [(path, root_p)]
        while stack:
            folder, folder_p = stack.pop()
            with self._call('scandir', folder_p) as entries:
                for entry in entries:
                    relative = folder + '/' + entry.name if folder else entry.name
                    try:
                        _parts(relative)
                        if self.smb:
                            info = entry.smb_info  # No per-file network round trips.
                            if info.file_attributes & 0x400:
                                raise StorageError('跳过重解析点')
                            is_dir = bool(info.file_attributes & 0x10)
                            size = info.end_of_file
                        else:
                            st = self._check(entry.stat(follow_symlinks=False))
                            is_dir, size = stat.S_ISDIR(st.st_mode), st.st_size
                    except (StorageError, OSError):
                        skipped += 1
                        continue
                    if search and is_dir:
                        if len(stack) >= 4096:
                            raise StorageError('请缩小查找范围')
                        child_p = folder_p + self.sep + entry.name
                        stack.append((relative, child_p))
                    if search and search not in entry.name.casefold():
                        continue
                    seen += 1
                    if seen <= offset:
                        continue
                    if len(items) == limit:
                        return dict(items=items, skipped=skipped, next_offset=offset + limit)
                    items.append(dict(path=relative, directory=is_dir, size=size))
        return dict(items=items, skipped=skipped, next_offset=None)

    def _tree(self, path):
        """Validate the whole subtree before any recursive mutation."""
        entries = []
        root_p = self.path(path)
        pending = [(path, root_p)]
        while pending:
            rel, p = pending.pop()
            st = self.checked(p)
            directory = stat.S_ISDIR(st.st_mode)
            entries.append((rel, p, directory, st.st_size))
            if directory:
                for name in self._children(p):
                    _parts(name)
                    if len(pending) + len(entries) >= 2048:
                        raise StorageError('单次递归最多 2048 项，请分目录操作')
                    pending.append((rel + '/' + name, p + self.sep + name))
        return entries

    @staticmethod
    def _image_preview(raw):
        import io
        try:
            from PIL import Image, ImageOps
        except ImportError:
            raise StorageError('此屏缺少图片预览组件') from None
        try:
            with Image.open(io.BytesIO(raw), formats=['JPEG', 'PNG', 'WEBP', 'GIF']) as img:
                if img.width * img.height > 24_000_000:
                    raise StorageError('图片超过 2400 万像素，请先缩小图片')
                fmt = img.format
                if fmt == 'JPEG':
                    with contextlib.suppress(Exception):
                        img.draft('RGB', (960, 720))
                # First frame only. Shrink before rotating and discard EXIF/GPS.
                img.thumbnail((960, 720))
                oriented = ImageOps.exif_transpose(img)
                if oriented.mode in ('RGBA', 'LA') or (oriented.mode == 'P' and 'transparency' in oriented.info):
                    rgba = oriented.convert('RGBA')
                    bg = Image.new('RGB', rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.getchannel('A'))
                    thumb = bg
                else:
                    thumb = oriented.convert('RGB')
                for width, quality in ((960, 82), (720, 73), (520, 64), (360, 55), (240, 45)):
                    thumb.thumbnail((width, width))
                    buf = io.BytesIO()
                    thumb.save(buf, format='JPEG', quality=quality)
                    if buf.tell() <= 30 * 1024:
                        return fmt, base64.b64encode(buf.getvalue()).decode('ascii')
                else:
                    raise StorageError('预览过大，请缩小图片后重试')
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            raise StorageError('无法预览此图片，请检查文件格式') from None

    def _fetch_card(self, d):
        import hashlib
        expected = _number(d['expected_size'], 1, CARD_MAX) if 'expected_size' in d else None
        digest = d.get('sha256')
        if 'sha256' in d and (not isinstance(digest, str) or not re.fullmatch('[0-9a-fA-F]{64}', digest)):
            raise StorageError('附件校验值无效')
        name = d.get('path')
        if 'path' in d:
            # Fail before consuming a one-use URL. _stage still enforces no replacement.
            dest = self.path(name, new=True)
            try:
                self.checked(dest)
            except OSError as e:
                if e.errno != errno.ENOENT:
                    raise
            else:
                raise StorageError('目标已存在，请换一个文件名')
        self._space(expected or 0)
        raw = _download_card(d.get('attachment_url'), expected)
        if digest and hashlib.sha256(raw).hexdigest() != digest.lower():
            raise StorageError('附件校验值与原件不符，未保存')
        out = dict(size=len(raw))
        ext = Path(name).suffix.lower() if name else ''
        if not name or ext in (*CARD_IMAGES.values(), '.jpeg'):
            fmt, out['jpeg'] = self._image_preview(raw)
            suffix = CARD_IMAGES[fmt]
            if name is None:
                name = 'Muse-' + secrets.token_hex(8) + suffix
                dest = self.path(name, new=True)
            elif ext != suffix and not (fmt == 'JPEG' and ext == '.jpeg'):
                raise StorageError('图片内容与文件扩展名不匹配')
        elif ext == '.pdf' and not raw.startswith(b'%PDF-'):
            raise StorageError('下载内容与 PDF 格式不符')
        elif ext in {'.txt', '.md', '.csv', '.log'} and b'\0' not in raw[:2048]:
            out['excerpt'] = raw[:2048].decode('utf-8-sig', errors='replace').strip()[:600]
        self._stage(dest, False, len(raw), content=raw)
        return dict(out, path=name)


    def _card_preview(self, path, name, st):
        """Read in the existing workspace context. Never put the original file in the inbox."""
        if not stat.S_ISREG(st.st_mode):
            raise StorageError('请指定文件，不能发送目录')
        out = dict(path=name, size=st.st_size)
        ext = Path(name).suffix.lower()
        if ext in {'.txt', '.md', '.csv', '.log'}:
            with self._open(path, 'rb') as f:
                raw = f.read(2048)
            if b'\0' not in raw:
                out['excerpt'] = raw.decode('utf-8-sig', errors='replace').strip()[:600]
        elif ext in {'.jpg', '.jpeg', '.png', '.webp', '.gif'}:
            if not 0 < st.st_size <= CARD_MAX:
                raise StorageError('预览图片需在 16 MiB 以内，请先缩小图片')
            with self._open(path, 'rb') as f:
                raw = f.read(st.st_size + 1)
            if len(raw) != st.st_size:
                raise StorageError('图片传输尚未完成，请稍后重试')
            _, out['jpeg'] = self._image_preview(raw)
        return out

    def run(self, d):
        action = d.get('action', 'status')
        if action == 'status':
            return self.capacity()
        if action == 'card_fetch':
            return self._fetch_card(d)
        name = d.get('path', '')
        for flag in ('overwrite', 'recursive'):
            if flag in d and type(d[flag]) is not bool:
                raise StorageError('覆盖及递归参数必须为布尔值')
        overwrite = d.get('overwrite', False)
        recursive = d.get('recursive', False)
        offset = _number(d.get('offset', 0), 0, 2**63 - 1)
        if action in ('list', 'search'):
            query = d.get('query') if action == 'search' else ''
            if not isinstance(query, str) or (action == 'search' and not query.strip()):
                raise StorageError('请指定要查找的文件名')
            return self._list(name, query.strip().casefold(), offset, _number(d.get('limit', 30), 1, 80))
        p = self.path(name, new=action in ('write', 'mkdir'), root=action == 'stat')
        if action == 'mkdir':
            self._call('mkdir', p)
            return dict(path=name)
        if action in ('read', 'write', 'append') and d.get('encoding', 'utf8') not in ('utf8', 'base64'):
            raise StorageError('编码仅支持 utf8 和 base64')
        binary = d.get('encoding') == 'base64'
        if action in ('write', 'append'):
            text = d.get('content')
            if not isinstance(text, str):
                raise StorageError('请提供要写入的内容')
            try:
                data = base64.b64decode(text, validate=True) if binary else text.encode()
            except ValueError:
                raise StorageError('内容编码无效') from None
            size = len(data)
            if size > CHUNK:
                raise StorageError('请分块写入，每块最多 24 KiB')
            if action == 'write':
                self._stage(p, overwrite, size, content=data)
            else:
                self._space(size)
                before = self.checked(p).st_size
                if 'offset' in d and before != offset:
                    raise StorageError('文件长度已变，请核对后再追加')
                with self._open(p, 'ab') as out:
                    out.write(data)
                size += before
                if self.checked(p).st_size != size:
                    raise StorageError('追加长度不符，保存结果待核对')
            return dict(path=name, size=size)
        st = self.checked(p)
        is_dir = stat.S_ISDIR(st.st_mode)
        if action == 'card_preview':
            return self._card_preview(p, name, st)
        if action == 'stat':
            return dict(path=name, size=st.st_size, directory=is_dir, modified=int(st.st_mtime))
        if action == 'read':
            limit = _number(d.get('limit', CHUNK), 1, CHUNK)
            with self._open(p, 'rb') as f:
                f.seek(offset)
                data = f.read(limit)
            end = offset + len(data)
            if binary:
                content = base64.b64encode(data).decode('ascii')
            else:
                dec = codecs.getincrementaldecoder('utf8')()
                content = dec.decode(data, final=end >= st.st_size)
                end -= len(dec.getstate()[0])
                if data and end == offset:
                    raise StorageError('请增大读取长度或使用 base64')
            return dict(path=name, content=content, size=st.st_size, next_offset=end if end < st.st_size else None)
        if action in ('move', 'rename', 'copy'):
            target = d.get('destination')
            dst = self.path(target, new=True)
            if (target.casefold() + '/').startswith(name.casefold() + '/'):
                raise StorageError('目标不能是原文件或原目录的子路径')
            if 'expected_size' in d and _number(d['expected_size'], 0, 2**63 - 1) != st.st_size:
                raise StorageError('暂存文件长度不符，未提交')
            if action != 'copy':
                self._move(p, dst, overwrite and not is_dir)
            elif is_dir:
                if not recursive:
                    raise StorageError('复制目录需设置 recursive=true')
                tree_entries = self._tree(name)
                total_sz = sum(sz for _, _, is_d, sz in tree_entries if not is_d)
                self._space(total_sz)
                for child, src_p, directory, size in tree_entries:
                    new = self.path(target + child[len(name):], new=True)
                    if directory:
                        self._call('mkdir', new)
                    else:
                        self._stage(new, False, size, src=src_p)
            else:
                self._stage(dst, overwrite, st.st_size, src=p)
            return dict(path=target)
        if action == 'delete':
            if recursive and is_dir:
                for _child, child_p, directory, _ in reversed(self._tree(name)):
                    self._call('rmdir' if directory else 'remove', child_p)
            else:
                self._call('rmdir' if is_dir else 'remove', p)
            return dict(deleted=name)
        raise StorageError('不支持的文件操作')


def _connect(t):
    # This function only runs in a short-lived worker with its own connection
    # cache. Never share credentials with the photo frame or music library.
    logging.disable(logging.CRITICAL)
    os.environ['SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT'] = '6'
    sys.path[:0] = [str(Path(__file__).with_name('thinksmart_smb_vendor.zip')),
                    '/usr/local/bin/thinksmart_smb_vendor.zip']
    sys.path.append('/usr/lib/python3/dist-packages')
    try:
        import smbclient
    except ImportError:
        raise StorageError('设备缺少 SMB 组件') from None
    smbclient.ClientConfig(skip_dfs=True, password='')
    host = _address(t['host'])
    kw = dict(port=t['port'], connection_cache={}, connection_timeout=5,
              username=t['username'], password=t['password'], require_signing=True)
    smbclient.register_session(host, **kw)
    share = Files('\\\\' + host + '\\' + t['share'], smbclient, kw)
    from smbclient._pool import get_smb_tree
    tree, _ = get_smb_tree(share.root, **kw)
    if tree.is_dfs_share:
        raise StorageError('请直接指定文件共享，不支持 DFS 重定向')
    root = share.path(t['folder'], root=True)
    if not stat.S_ISDIR(share.checked(root).st_mode):
        raise StorageError('授权路径必须是文件夹')
    return Files(root, smbclient, kw)


def _probe(fs, tag):
    step = '新建测试目录'
    created = False
    failure = ''
    directory = fs.path(tag, new=True)
    first = directory + fs.sep + 'a.txt'
    second = directory + fs.sep + 'b.txt'
    nested = directory + fs.sep + 'child'
    moved = nested + fs.sep + 'b.txt'
    try:
        fs._call('mkdir', directory)
        created = True
        step = '写入'
        fs._stage(first, False, 3, content=b'one')
        step = '列出文件'
        if 'a.txt' not in list(fs._children(directory)):
            raise StorageError('无法看到测试文件')
        step = '覆盖'
        fs._stage(first, True, 3, content=b'two')
        step = '读取'
        with fs._open(first, 'rb') as f:
            if f.read(4) != b'two':
                raise StorageError('读写结果不一致')
        step = '改名'
        fs._move(first, second, False)
        step = '移动'
        fs._call('mkdir', nested)
        fs._move(second, moved, False)
        step = '删除'
        fs._call('remove', moved)
        fs._call('rmdir', nested)
        fs._call('rmdir', directory)
        created = False
    except Exception as e:
        failure = f'{step}失败，{_error(e)}'
    finally:
        if created:
            for item in (first, second, moved):
                with contextlib.suppress(Exception):
                    fs._call('remove', item)
            with contextlib.suppress(Exception):
                fs._call('rmdir', nested)
            try:
                fs._call('rmdir', directory)
            except Exception:
                failure += f'。请检查测试目录 {tag} 是否有残留'
    if failure:
        raise StorageError(failure)
    return fs.capacity()


def _remote(target, request, *, test=False):
    tag = '.muse-test-' + secrets.token_hex(12) if test else ''
    payload = json.dumps([target, request, tag], ensure_ascii=False).encode()
    try:
        r = subprocess.run([WORKER_PYTHON, '-I', '-B', str(Path(__file__).resolve()), 'smb'],
                           input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=38 if request.get('action') == 'card_fetch' else 24, check=True)
        reply = json.loads(r.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        if test:
            raise StorageError(f'NAS 测试未完成，请检查网络和测试目录 {tag} 是否有残留') from None
        raise StorageError(_error(None, request.get('action') in WRITE)) from None
    if 'error' in reply:
        raise StorageError(reply['error'])
    return reply


def _worker():
    target, request, tag = json.load(sys.stdin)
    try:
        fs = _connect(target)
        return _probe(fs, tag) if tag else fs.run(request)
    except Exception as e:
        return dict(error=_error(e, request.get('action') in WRITE))


def manage(d, *, on_change=None):
    """Admin-only settings. Test before saving, and serialize with file I/O."""
    action = d.get('action')
    if action == 'status':
        try:
            return _public(_load())
        except StorageError as e:
            return dict(_public({}), configured=True, error_message=str(e), revision='invalid')
    with _lock():
        if action == 'revoke':
            if d.get('revision') != manage({'action': 'status'})['revision']:
                raise StorageError('存储设置已变更，请刷新')
            CONFIG.unlink(missing_ok=True)
            if callable(on_change):
                on_change('revoke', None)
            return _public({})
        cfg = _load()
        prev_rev = cfg.get('revision', 'local')
        if d.get('revision') != prev_rev:
            raise StorageError('存储设置已变更，请刷新')
        if action in ('test', 'grant'):
            t = _target(d.get('target'))
            info = _public({'target': t})['nas']
            if action == 'grant' and (d.get('confirmed') is not True or d.get('tested') != info):
                raise StorageError('请测试并确认本机授权目录')
            capacity = _remote(t, {}, test=True)
            if action == 'test':
                return dict(_public(cfg), tested=info, capacity=capacity)
            cfg = dict(target=t, default='nas')
            _save(cfg)
            if callable(on_change):
                on_change('grant', None)
            return dict(_public(cfg), capacity=capacity)
        if not cfg:
            raise StorageError('本机还没有授权 NAS')
        if action == 'refresh':
            return dict(_public(cfg), capacity=_remote(cfg['target'], {'action': 'status'}))
        if action == 'default' and d.get('default') in ('nas', 'local'):
            cfg['default'] = d['default']
            _save(cfg)
            if callable(on_change):
                on_change('default', prev_rev)
            return _public(cfg)
        raise StorageError('未知存储设置')


def dispatch(d):
    """Unix hook entry point. Never interpret a caller-supplied NAS address."""
    action = d.get('action', 'status')
    if action == 'card_fetch' and set(d) - {
        'action', 'location', 'revision', 'path', 'attachment_url', 'expected_size', 'sha256'
    }:
        raise StorageError('不支持的附件参数')
    if action != 'card_fetch' and (not isinstance(action, str) or action not in READ | WRITE or set(d) - {
        'action', 'location', 'revision', 'path', 'destination', 'content', 'encoding',
        'offset', 'limit', 'query', 'expected_size', 'recursive', 'overwrite'
    }):
        raise StorageError('不支持的文件操作或参数')
    cfg = _load()
    default = cfg.get('default', 'local')
    location = d.get('location', default)
    revision = cfg.get('revision', 'local')
    if location not in ('local', 'nas'):
        raise StorageError('请指定 local 或 nas')
    # A single card can target the device default. Pin the current grant here
    # and recheck it under the NAS lock. Explicit destinations still need status.
    default_card = action == 'card_fetch' and 'location' not in d
    needs_revision = cfg and action != 'status' and location == 'nas' and not default_card
    if ('revision' in d or needs_revision) and d.get('revision') != revision:
        raise StorageError('请先执行 status 核对存储位置，后续操作需带上当前 revision')
    result = dict(location=location, default=default, revision=revision, nas_configured=bool(cfg))
    if location == 'local':
        return result
    if not cfg:
        raise StorageError('本机未授权 NAS，请明确选择本机位置')
    with _lock(shared=action in READ):
        if _load().get('revision') != revision:
            raise StorageError('授权已变更，请重新核对位置')
        try:
            result.update(_remote(cfg['target'], d))
        except StorageError as e:
            if action != 'status':
                raise StorageError(f'NAS 操作失败，{e}。未改存本机') from None
            result.update(available=False, message=str(e))
        else:
            result['available'] = True
    return result


def local(d, result):
    """Called only from the SDK command, never as the client service user."""
    try:
        action = d.get('action', 'status')
        if action == 'status' and not LOCAL_ROOT.exists():
            usage = shutil.disk_usage(LOCAL_ROOT.parent)
            return dict(result, total_bytes=usage.total, avail_bytes=usage.free)
        LOCAL_ROOT.mkdir(mode=0o700, exist_ok=True)
        fs = Files(LOCAL_ROOT)
        if not stat.S_ISDIR(fs.checked(fs.root).st_mode):
            raise StorageError('本机工作目录无效')
        fd = os.open(fs.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            op = (fcntl.LOCK_SH if action in READ else fcntl.LOCK_EX) | fcntl.LOCK_NB
            deadline = time.monotonic() + 1.5
            while True:
                try:
                    fcntl.flock(fd, op)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StorageError('存储操作进行中，请稍后重试') from None
                    time.sleep(0.05)
            return dict(result, **fs.run(d))
        finally:
            os.close(fd)
    except Exception as e:
        raise StorageError(_error(e, d.get('action') in WRITE)) from None


if __name__ == '__main__' and sys.argv[1:] == ['smb']:
    print(json.dumps(_worker(), ensure_ascii=False))
