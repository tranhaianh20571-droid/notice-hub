"""Best-effort source images from URLs explicitly supplied in admitted OneBot events."""
from __future__ import annotations

import http.client
import io
import ipaddress
import logging
import socket
import ssl
import threading
import time
from collections import deque
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

from noticehub.application.source_media import MAX_IMAGE_BYTES, MAX_ITEMS
from noticehub.ingest.attachments import REDIRECT_STATUSES, _default_resolver, _prepare_target

_QQ_HOSTS = frozenset({'gchat.qpic.cn', 'multimedia.nt.qq.com.cn'})
_KINDS = ('image', 'sticker', 'animation')
_MAX_URL = 4096
_MAX_PENDING = 32  # Includes the running download, across all cache instances.
_TIMEOUT = 8
_DEADLINE = 25
_MAX_REDIRECTS = 2
_OVER_LIMIT = object()
_LOG = logging.getLogger(__name__)


def _host(url):
    if (not isinstance(url, str) or not 0 < len(url) <= _MAX_URL or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url) or '\\' in url or '#' in url):
        return None
    try:
        u = urlsplit(url)
        if (u.scheme == 'https' and u.hostname in _QQ_HOSTS
                and u.netloc.lower() in (u.hostname, u.hostname + ':443')):
            return u.hostname
    except ValueError:
        pass
    return None


def _resolve(host, port):
    addresses = _default_resolver(host, port)
    # _prepare_target also rejects private, mixed, mapped-private and special IPs.
    # Avoid transition/tunneled addresses with embedded routes and scoped literals.
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if (not ip.is_global or '%' in address or (ip.version == 6 and
                (ip.sixtofour is not None or ip.teredo is not None or ip.ipv4_mapped is not None))):
            raise ValueError('invalid destination')
    return addresses


@contextmanager
def _request(target, timeout):
    # Connect only to the already vetted IP. TLS and Host use the original CDN name.
    # No urllib opener, environment proxy, cookies, authentication or automatic redirects.
    context = ssl.create_default_context()
    with socket.create_connection((target.ip, target.port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=target.host) as tls:
            conn = http.client.HTTPConnection(target.host, timeout=timeout)
            conn.sock = tls
            conn.auto_open = False
            try:
                conn.request('GET', target.request_path, headers={'Accept-Encoding': 'identity', 'Connection': 'close'})
                with conn.getresponse() as response:
                    yield response
            finally:
                conn.close()


def _download(url):
    origin = _host(url)
    if not origin:
        return None
    deadline = time.monotonic() + _DEADLINE
    for hop in range(_MAX_REDIRECTS + 1):
        target = _prepare_target(url, _resolve)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        with _request(target, min(_TIMEOUT, remaining)) as response:
            if response.status in REDIRECT_STATUSES:
                location = response.getheader('Location')
                if (hop == _MAX_REDIRECTS or not location or len(location) > _MAX_URL or not location.isascii()
                        or any(ord(c) <= 32 or ord(c) == 127 for c in location) or '\\' in location):
                    return None
                url = urljoin(url, location)
                if _host(url) != origin:
                    return None
                continue
            if response.status != 200 or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                return None
            length = response.getheader('Content-Length')
            if length is not None:
                if not length.isascii() or not length.isdigit():
                    return None
                digits = length.lstrip('0') or '0'
                if len(digits) > len(str(MAX_IMAGE_BYTES)) or int(digits) > MAX_IMAGE_BYTES:
                    return _OVER_LIMIT
                length = int(digits)
                if length == 0:
                    return None
            with io.BytesIO() as body:
                while time.monotonic() < deadline:
                    room = MAX_IMAGE_BYTES - body.tell()
                    chunk = response.read1(min(64 * 1024, room + 1))
                    if not chunk:
                        if not body.tell() or (length is not None and length != body.tell()):
                            return None
                        return body.getvalue()
                    if len(chunk) > room:
                        return _OVER_LIMIT
                    body.write(chunk)
    return None


class _Downloads:
    def __init__(self, capacity=_MAX_PENDING):
        self.capacity = capacity
        self.lock = threading.Lock()
        self.jobs = deque()
        self.pending = set()
        self.worker = None

    def submit(self, cache, sid, mid, url):
        key = (sid, mid)
        with self.lock:
            if key in self.pending or len(self.pending) >= self.capacity:
                return False
            self.jobs.append((cache, sid, mid, url))
            self.pending.add(key)
            if self.worker is None:
                try:
                    self.worker = threading.Thread(target=self._run, name='source-media-fetch', daemon=True)
                    self.worker.start()
                except RuntimeError:
                    self.worker = None
                    self.jobs.pop()
                    self.pending.remove(key)
                    return False
            return True

    def _run(self):
        while True:
            with self.lock:
                if not self.jobs:
                    self.worker = None
                    return
                cache, sid, mid, url = self.jobs.popleft()
            try:
                data = _download(url)
                if data is _OVER_LIMIT:
                    cache.mark_over_limit(sid, mid)
                elif data:
                    # The cache checks the ORIGINAL slot incarnation, expiry, decoded frames,
                    # image/total byte budgets and publishes within its writer transaction.
                    cache.complete_missing(sid, mid, data)
            except Exception:
                # Transport exceptions can carry the signed URL; never log their text or traceback.
                _LOG.debug('Source image unavailable; download skipped')
            finally:
                data = None
                with self.lock:
                    self.pending.discard((sid, mid))


_DOWNLOADS = _Downloads()


def schedule_source_media(cache, record, *, slots=None):
    """Schedule after first accepted capture. Pass its returned slots when available.

    Two-argument callers must serialize capture and this lookup against source replacement.
    Returns the number admitted; all DNS, TLS and payload handling run in the worker.
    """
    if not isinstance(record, dict) or record.get('source') != 'onebot':
        return 0
    sid, group, items = record.get('msg_id'), record.get('group_id'), record.get('source_media')
    if (not isinstance(sid, str) or not 0 < len(sid) <= 512 or not isinstance(group, str)
            or not 0 < len(group) < len(sid) or not sid.startswith(f'onebot:{group}:')
            or len(sid) <= len(group) + len('onebot::') or not isinstance(items, (list, tuple))):
        return 0
    candidates = {i: (item['kind'], item['url']) for i, item in enumerate(items[:MAX_ITEMS])
                  if isinstance(item, dict) and item.get('kind') in _KINDS and _host(item.get('url'))}
    if not candidates:
        return 0
    admitted = 0
    try:
        for row in slots if slots is not None else cache.list_for_sources([sid]):
            pos = row.get('order')
            if (row.get('source_id') != sid or row.get('state') != 'missing' or row.get('reason') != 'no_bytes'
                    or type(pos) is not int or pos not in candidates):
                continue
            kind, url = candidates[pos]
            mid = row.get('id')
            if row.get('kind') == kind and isinstance(mid, str) and 0 < len(mid) <= 128:
                admitted += _DOWNLOADS.submit(cache, sid, mid, url)
    except Exception:
        _LOG.debug('Source image slots unavailable; scheduling skipped')
    return admitted
