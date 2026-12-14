"""Extract only ordinary media nodes belonging to the supplied message (never replies/history)."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping

from noticehub.application.source_media import MAX_ITEMS


def _slot(kind, data):
    item = {'kind': kind}
    if isinstance(data.get('bytes'), bytes):
        item['bytes'] = data['bytes']
    elif isinstance(data.get('base64'), str):
        item['base64'] = data['base64']
    else:
        ref = data.get('file')
        if isinstance(ref, str) and ref.startswith('base64://'):
            item['base64'] = ref[9:]
    url = data.get('url')
    if isinstance(url, str) and len(url) <= 4096 and url.startswith('https://'):
        item['url'] = url  # transient candidate; the downloader checks the platform allowlist
    return item


def onebot_media(payload):
    if not isinstance(payload, Mapping) or not payload.get('message_id') or not isinstance(payload.get('message'), list):
        return []
    result = []
    for seg in payload['message']:
        if not isinstance(seg, dict):
            continue
        kind, data = seg.get('type'), seg.get('data')
        if kind not in ('image', 'face', 'mface', 'animation') or not isinstance(data, dict):
            continue
        if kind == 'image' and (str(data.get('sub_type')) == '1' or re.fullmatch(r'\[[^\[\]]{1,12}\]', str(data.get('summary') or ''))):
            kind = 'sticker'
        if kind in ('face', 'mface'):
            kind = 'sticker'
        result.append(_slot(kind, data))
        if len(result) > MAX_ITEMS:
            break
    return result


def qqbot_media(attachments):
    result = []
    for node in attachments if isinstance(attachments, (list, tuple)) else ():
        data = node if isinstance(node, Mapping) else {k: getattr(node, k, None) for k in ('content_type', 'url', 'bytes', 'base64')}
        mime = data.get('content_type')
        if isinstance(mime, str) and mime.lower().startswith('image/'):
            result.append(_slot('image', data))
            if len(result) > MAX_ITEMS:
                break
    return result


def _object(encoded):
    if isinstance(encoded, dict):
        return encoded
    if isinstance(encoded, str):
        try:
            obj = json.loads(encoded)
            return obj if isinstance(obj, dict) else {}
        except (ValueError, RecursionError):
            pass
    return {}


def _list(value):
    return value if isinstance(value, list) else ()


def _dingtalk_image(content):
    data = _object(content)
    mime = data.get('mimeType') or data.get('mime') or data.get('content_type')
    if mime and (not isinstance(mime, str) or mime.lower() not in ('image/jpeg', 'image/png', 'image/webp', 'image/gif')):
        return []
    filename = data.get('filename') or data.get('fileName')
    image_name = isinstance(filename, str) and re.search(r'\.(?:jpe?g|png|gif|webp)\Z', filename, re.I)
    slot = _slot('image', data)
    # Neither filename nor URL is opened. Byte validation belongs to the cache.
    if mime or image_name or 'bytes' in slot or 'base64' in slot or 'url' in slot:
        return [slot]
    return []


def dingtalk_media(content, content_type):
    if str(content_type) == '2':
        return _dingtalk_image(content)
    if str(content_type) != '3100':
        return []
    result = []
    for attachment in _list(_object(content).get('attachments')):
        if not isinstance(attachment, dict) or str(attachment.get('type')) != '3100':
            continue
        extension = _object(attachment.get('extension'))
        for block in _list(_object(extension.get('payloadV2')).get('contents')):
            if not isinstance(block, dict):
                continue
            nested = block.get('text')
            for node in (block, *_list(nested.get('items') if isinstance(nested, dict) else None)):
                if not isinstance(node, dict):
                    continue
                kind = node.get('type')
                if kind not in ('image', 'picture', 'sticker', 'emoji', 'animation'):
                    continue
                data = node.get('data') or node.get(kind)
                if kind in ('picture', 'emoji'):
                    kind = {'picture': 'image', 'emoji': 'sticker'}[kind]
                result.append(_slot(kind, data if isinstance(data, dict) else {}))
                if len(result) > MAX_ITEMS:
                    return result
    return result
