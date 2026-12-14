"""Ordered message content; media locations never enter the block store.

Adapters pass only the body of the current message. Cache owners supply its
admitted source ID and manage these rows in the existing cache transaction.
"""
from __future__ import annotations

import ipaddress
import json
import re
from itertools import chain
from urllib.parse import parse_qsl, unquote, urlsplit

_MAX_BLOCKS = 256
_MAX_TEXT = 32_768
_MAX_URL = 2048
_MEDIA_ID = re.compile(r'[0-9a-f]{64}')
_HTTP = re.compile(r'https?://[^\s<>"\u3000]+', re.I)
_INLINE = re.compile(r'(?:data:[\w.+/-]+;base64,|base64://)[A-Za-z0-9+/=_-]+', re.I)
_SECRET = re.compile(r'\b(?:bearer\s+[^\s,;]+|(?:password|passwd|access[_-]?token|refresh[_-]?token|api[_-]?key|authorization|cookie)\s*[:=]\s*[^\r\n]+)', re.I)
# Unknown query keys are not copied. In particular, signed CDN and platform
# download URLs are not made durable just because they occur in a title.
_PUBLIC_QUERY = {'id', 'docid', 'doc_id', 'page', 'p', 'v', 'q', 'articleid', 'itemid'}
_QQ_MEDIA = ('image', 'face', 'mface', 'animation')
_DT_MEDIA = ('image', 'picture', 'sticker', 'emoji', 'animation')
_LABELS = {'forward': '[合并转发]', 'node': '[转发消息]', 'record': '[语音]',
           'video': '[视频]', 'file': '[文件]', 'dice': '[骰子]', 'rps': '[猜拳]'}


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _array(value):
    return value if isinstance(value, list) else ()


def _string(value):
    return value if isinstance(value, str) else ''


def safe_card_target(value):
    """Accept an explicit public HTTP(S) target unchanged, or omit it entirely."""
    if not isinstance(value, str) or not value or len(value) > _MAX_URL:
        return ''
    decoded = unquote(value)
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '\\<>"' for c in value) or any(
            ord(c) < 32 or ord(c) == 127 or c == '\\' for c in decoded):
        return ''
    try:
        url = urlsplit(value)
        host = (url.hostname or '').lower().rstrip('.')
        if (url.scheme not in ('http', 'https') or not host or url.username is not None
                or url.password is not None or '%' in url.netloc or url.fragment
                or url.port not in (None, 80, 443)):
            return ''
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Browsers accept several non-canonical numeric IPv4 notations.
            labels = host.encode('idna').decode('ascii').lower().split('.')
            if (len(labels) < 2 or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', s) for s in labels)
                    or not re.fullmatch(r'[a-z][a-z0-9-]*', labels[-1])
                    or labels[-1] in ('localhost', 'local', 'internal', 'lan', 'home', 'onion')):
                return ''
        else:
            if not address.is_global or address.is_multicast:
                return ''
        for key, val in parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=16):
            if key.lower() not in _PUBLIC_QUERY or not re.fullmatch(r'[\w .-]{1,128}', val):
                return ''
    except (ValueError, UnicodeError):
        return ''
    return value


def _display(text):
    text = _HTTP.sub(lambda m: m[0] if safe_card_target(m[0]) else '[链接已省略]', text)
    return _SECRET.sub('[凭据已省略]', _INLINE.sub('[媒体数据已省略]', text))


def _text(value):
    return {'type': 'text', 'text': value}


def _card(label, target=None):
    block = {'type': 'card', 'text': label or '[卡片消息]'}
    url = safe_card_target(target)
    if url:
        block['url'] = url
    return block


def _normalized(blocks):
    """Allowlist durable fields; over-budget sources use the legacy text view."""
    result, pending = [], []
    chars = 0

    def flush():
        if pending:
            result.append(_text(_display(''.join(pending))))
            pending.clear()

    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get('type')
        if kind == 'text' or kind == 'card':
            text = _string(block.get('text'))
            chars += len(text)
            if chars > _MAX_TEXT:
                return []
            if kind == 'text':
                if text:
                    pending.append(text)
                continue
            flush()
            result.append(_card(_display(text), block.get('url')))
        elif kind == 'media':
            pos = block.get('order')
            if type(pos) is int and pos >= 0:
                flush()
                result.append({'type': 'media', 'order': pos})
        if len(result) > _MAX_BLOCKS:
            return []
    flush()
    return result if len(result) <= _MAX_BLOCKS else []


def _qq_card(data):
    card = _object(data.get('data'))
    meta = _object(card.get('meta'))
    # OneBot JSON wrappers have different destination fields for news shares
    # and mini-app shares. Do not search the payload for a URL (e.g. preview).
    news = _object(meta.get('news'))
    detail = _object(meta.get('detail_1'))
    if news and detail:  # ambiguous destination
        return _card('')
    node = news or detail
    return _card(_string(node.get('title')) or _string(card.get('prompt')),
                 news.get('jumpUrl') if news else detail.get('qqdocurl'))


def _qq_nodes(message):
    pos = 0
    for node in _array(message):
        if not isinstance(node, dict):
            continue
        kind, data = node.get('type'), node.get('data')
        if not isinstance(kind, str) or not isinstance(data, dict):
            continue
        if kind in _QQ_MEDIA:
            yield {'type': 'media', 'order': pos}
            pos += 1
        elif kind == 'text':
            yield _text(_string(data.get('text')))
        elif kind == 'json':
            yield _qq_card(data)
        elif kind == 'share':
            yield _card(_string(data.get('title')), data.get('url'))
        elif kind == 'at':
            qq = data.get('qq')
            name = _string(data.get('name')) or (str(qq) if type(qq) in (str, int) else '')
            yield _text('@' + (name or '某人'))
        elif kind != 'reply':
            yield _text(_LABELS.get(kind, '[消息]'))


def onebot_source_blocks(message):
    """Structured segments only. Never reparse flattened CQ strings or replies."""
    return _normalized(_qq_nodes(message))


def _dt_nodes(content):
    pos = 0
    for attachment in _array(_object(content).get('attachments')):
        if not isinstance(attachment, dict):
            continue
        kind = str(attachment.get('type'))
        ext = _object(attachment.get('extension'))
        label = next((_string(ext.get(k)) for k in ('desc', 'biz_custom_title', 'replyContent')
                      if _string(ext.get(k)).strip()), '')
        if kind == '1200':
            # The observed 1200 envelope identifies a link card, but its
            # replyContent/desc is only a label. Never synthesize a URL.
            yield _card(label, ext.get('linkUrl'))
        if kind != '3100':
            continue
        has_body = False
        for block in _array(_object(ext.get('payloadV2')).get('contents')):
            if not isinstance(block, dict):
                continue
            items = _array(_object(block.get('text')).get('items')) if isinstance(block.get('text'), dict) else ()
            for node in chain((block,), items):
                if not isinstance(node, dict):
                    continue
                node_type = node.get('type')
                if node_type in _DT_MEDIA:
                    yield {'type': 'media', 'order': pos}
                    pos += 1
                elif node_type == 'newLine':
                    yield _text('\n')
                elif node_type == 'text' and isinstance(node.get('data'), dict):
                    text = _string(node['data'].get('text'))
                    has_body |= bool(text.strip())
                    yield _text(text)
        if not has_body and label:
            yield _card(label)


def dingtalk_source_blocks(content, content_type):
    return _normalized(_dt_nodes(content)) if str(content_type) == '3100' else []


def init_blocks(db):
    db.execute('CREATE TABLE IF NOT EXISTS source_blocks (sid TEXT PRIMARY KEY, body TEXT NOT NULL)')


def save_blocks(db, sid, blocks):
    """First admission wins, including repeat captures; no callers' media IDs."""
    normalized = _normalized(_array(blocks))
    if normalized:
        db.execute('INSERT OR IGNORE INTO source_blocks(sid,body) VALUES (?,?)',
                   (sid, json.dumps(normalized, ensure_ascii=True, separators=(',', ':'))))


def delete_blocks(db, sid):
    db.execute('DELETE FROM source_blocks WHERE sid=?', (sid,))


def list_blocks(db, source_ids, media_rows):
    """Join by (message ID, original slot), not array index or a flat task ID."""
    ids = {(r['source_id'], r['order']): r['id'] for r in media_rows
           if isinstance(r, dict) and isinstance(r.get('source_id'), str)
           and type(r.get('order')) is int and _MEDIA_ID.fullmatch(_string(r.get('id')))}
    groups = []
    for sid in dict.fromkeys(source_ids):
        row = db.execute('SELECT body FROM source_blocks WHERE sid=?', (sid,)).fetchone()
        if not row:
            continue
        try:
            blocks = _normalized(_array(json.loads(row[0])))
        except (ValueError, TypeError, RecursionError):
            continue
        for block in blocks:
            if block['type'] == 'media' and (mid := ids.get((sid, block['order']))):
                block['id'] = mid
        if blocks:
            groups.append({'source_id': sid, 'blocks': blocks})
    return groups
