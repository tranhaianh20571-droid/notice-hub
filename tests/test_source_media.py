"""Source media tests use generated images, temporary app data and no network."""
from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from noticehub.application import source_media as sm
from noticehub.receivers.media_intake import dingtalk_media, onebot_media, qqbot_media


def image(fmt='PNG', multiple=False):
    out = io.BytesIO()
    opts = {'save_all': True, 'append_images': [Image.new('RGB', (4, 4), 'blue')]} if multiple else {}
    Image.new('RGB', (4, 4), 'red').save(out, fmt, **opts)
    return out.getvalue()


class SourceMediaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = sm.SourceMediaCache(Path(temp.name))
        self.peer = sm.SourceMediaCache(Path(temp.name))

    def put(self, n, *items):
        return self.cache.capture_record({'source': 'wechat', 'group_id': 'g', 'msg_id': 'wechat:g:' + n, 'source_media': list(items)})

    def test_order_scope_mime_and_shared_blob(self):
        a, b = 'wechat:g:a', 'wechat:g:b'
        raw = image()
        p, q = self.put('a', {'kind': 'sticker', 'bytes': raw}, {'kind': 'image', 'base64': base64.b64encode(image('GIF', True)).decode()})
        r, = self.put('b', {'kind': 'image', 'bytes': raw})
        self.assertEqual([r['id'], p['id'], q['id']], [row['id'] for row in self.peer.list_for_sources([b, a, b])])
        self.assertEqual(('sticker', 'animation', 1), (p['kind'], q['kind'], q['order']))
        self.assertEqual(('image/png', raw), self.peer.read_for_sources([a], p['id']))
        self.assertIsNone(self.peer.read_for_sources([b], p['id']))
        self.assertIsNone(self.peer.read_for_sources([a], '../index.sqlite3'))
        self.assertEqual(2, len(list(self.cache.root.glob('*.blob'))))
        self.cache.release_if_unreferenced([a, a])
        self.peer.release_if_unreferenced([a])
        self.assertEqual(('image/png', raw), self.cache.read_for_sources([b], r['id']))
        self.assertEqual(1, len(list(self.cache.root.glob('*.blob'))))
        self.cache.release_if_unreferenced([b])
        self.assertEqual([], list(self.cache.root.glob('*.blob')))

    def test_candidate_expires_retained_survives_and_replays_do_not_renew(self):
        raw = {'kind': 'image', 'bytes': image()}
        with mock.patch.object(sm.time, 'time', return_value=100):
            first, = self.put('a', raw)
            last, = self.put('b', raw)
        with mock.patch.object(sm.time, 'time', return_value=100 + 86399):
            self.assertEqual([first], self.put('a', raw))
            self.cache.retain(['wechat:g:b'])
            self.peer.retain(['wechat:g:b'])
        with mock.patch.object(sm.time, 'time', return_value=100 + 86400):
            self.peer.prune()
            self.assertEqual([last], self.cache.list_for_sources(['wechat:g:a', 'wechat:g:b']))

    def test_task_retain_before_capture_is_honored_and_release_cancels_it(self):
        a, b = 'wechat:g:a', 'wechat:g:b'
        with mock.patch.object(sm.time, 'time', return_value=100):
            self.peer.retain([a, b])
            self.peer.release_if_unreferenced([b])
            kept, = self.put('a', {'kind': 'image', 'bytes': image()})
            self.put('b', {'kind': 'image', 'bytes': image()})
        with mock.patch.object(sm.time, 'time', return_value=86500):
            self.assertEqual([kept], self.cache.list_for_sources([a, b]))

    def test_quota_counts_disk_and_temp_and_does_not_evict_shared_files(self):
        raw = image()
        self.put('a', {'kind': 'image', 'bytes': raw})
        extra = self.cache.root / 'interrupted.tmp'
        extra.write_bytes(b'x' * 20)
        other = image('GIF')
        with mock.patch.object(sm, 'MAX_BYTES', sm.INDEX_RESERVE + len(raw) + len(other) + 19):
            item, = self.put('b', {'kind': 'image', 'bytes': other})
            self.assertEqual(('over_limit', 'quota'), (item['state'], item['reason']))
            same, = self.put('c', {'kind': 'image', 'bytes': raw})
            self.assertEqual('ready', same['state'])
            self.assertFalse((self.cache.root / 'incoming.part').exists())

    def test_decode_limits_invalid_base64_disallowed_paths_and_non_message_sources(self):
        p, q, r, s = self.put('a', {'kind': 'image', 'path': __file__}, {'kind': 'image', 'base64': '***'},
                             {'kind': 'image', 'bytes': b'GIF89a invalid'}, {'kind': 'image', 'bytes': b'x' * (sm.MAX_IMAGE_BYTES + 1)})
        self.assertEqual(['no_bytes', 'invalid', 'invalid', 'byte_limit'], [i['reason'] for i in (p, q, r, s)])
        with mock.patch.object(sm, 'MAX_FRAME_PIXELS', 20):
            anim, = self.put('b', {'kind': 'image', 'bytes': image('GIF', True)})
            self.assertEqual('over_limit', anim['state'])
        with mock.patch.object(sm, 'MAX_PIXELS', 10):
            large, = self.put('c', {'kind': 'image', 'bytes': image()})
            self.assertEqual('pixel_limit', large['reason'])
        for source, sid in [('chaoxing', 'chaoxing:g:1'), ('wechat', 'wechat:other:1'), ('onebot', '')]:
            self.assertEqual([], self.cache.capture_record(dict(source=source, group_id='g', msg_id=sid, source_media=[{'kind': 'image'}])))
        self.assertEqual([], list(self.cache.root.glob('*.blob')))

    def test_delete_races_completion_and_old_slot_cannot_be_restored(self):
        item, = self.put('a', {'kind': 'sticker'})
        sid = item['source_id']
        raw = image()
        barrier = threading.Barrier(2)
        def finish():
            barrier.wait(timeout=5)
            self.peer.complete_missing(sid, item['id'], raw)
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(finish)
            barrier.wait(timeout=5)
            self.cache.release_if_unreferenced([sid])
            future.result(timeout=10)
        self.assertEqual([], self.peer.list_for_sources([sid]))
        replacement, = self.put('a', {'kind': 'image'})
        self.assertFalse(self.peer.complete_missing(sid, item['id'], raw))
        self.assertTrue(self.cache.complete_missing(sid, replacement['id'], raw))
        self.assertFalse(self.cache.complete_missing(sid, replacement['id'], raw))

    def test_unlink_failure_reported_and_retryable(self):
        item, = self.put('a', {'kind': 'image', 'bytes': image()})
        sid = item['source_id']
        with mock.patch.object(Path, 'unlink', side_effect=PermissionError('busy')):
            with self.assertRaises(PermissionError):
                self.peer.release_if_unreferenced([sid])
        self.assertEqual([item], self.peer.list_for_sources([sid]))
        self.cache.release_if_unreferenced([sid])
        self.assertFalse(list(self.cache.root.glob('*.blob')))

    def test_ordinary_segments_ignore_replies_cq_strings_and_fallback_ids(self):
        payload = {'message_id': 2, 'message': [
            {'type': 'reply', 'data': {'message': [{'type': 'image'}]}},
            {'type': 'image', 'data': {'file_size': 40, 'file': 'base64://YWJj'}},
            {'type': 'image', 'data': {'sub_type': '1', 'url': 'https://example.invalid/face'}},
            {'type': 'mface', 'data': {'file': __file__}}, {'type': 'face', 'data': {'id': 2}}]}
        slots = onebot_media(payload)
        self.assertEqual(['image', 'sticker', 'sticker', 'sticker'], [s['kind'] for s in slots])
        self.assertEqual('YWJj', slots[0]['base64'])
        self.assertEqual({'kind': 'sticker'}, slots[2])
        self.assertEqual([], onebot_media(dict(payload, message_id=None)))
        self.assertEqual([], onebot_media(dict(payload, message='[CQ:image,file=untrusted]')))
        self.assertEqual([{'kind': 'image'}], qqbot_media([{'content_type': 'image/png', 'url': 'file:///x'}, {'content_type': 'video/mp4'}]))

    def test_dingtalk_card_only_typed_nodes_not_link_previews_or_quoted_images(self):
        block = {'type': 'markdown', 'text': {'items': [{'type': 'image', 'data': {'base64': 'YQ=='}},
                 {'type': 'newLine'}, {'type': 'emoji', 'data': {'id': 5}}, {'type': 'quote', 'data': {'type': 'image'}}]}}
        extension = json.dumps({'payloadV2': json.dumps({'contents': [block]})})
        card = {'attachments': [{'type': 1200, 'extension': extension}, {'type': 3100, 'extension': extension}]}
        self.assertEqual([{'kind': 'image', 'base64': 'YQ=='}, {'kind': 'sticker'}], dingtalk_media(card, 3100))
        self.assertEqual([], dingtalk_media(card, 1))

    def test_dingtalk_image_only_plain_rows_keep_original_identity_and_empty_body(self):
        from noticehub.receivers.dingtalk_receiver import _message_from_plain_row, parse_dingtalk_content
        def row(kind, content, cid='g', mid='m'):
            return _message_from_plain_row(dict(cid=cid, mid=mid, senderId='s', createdAt=1000,
                                               contentType=kind, content=json.dumps(content)), {}, {'g'})
        raw = image()
        inline = {'mimeType': 'image/png', 'base64': base64.b64encode(raw).decode()}
        self.assertEqual('', parse_dingtalk_content(json.dumps(inline), 2))
        record = row(2, inline)
        self.assertEqual(('dingtalk:g:m', ''), (record['msg_id'], record['content']))
        entry, = self.cache.capture_record(record)
        self.assertEqual(('image/png', raw), self.cache.read_for_sources(['dingtalk:g:m'], entry['id']))
        self.assertEqual([{'type': 'media', 'order': 0}], record['source_blocks'])
        only_name = row(2, {'filename': 'sample.png'}, mid='n')
        self.assertEqual('missing', self.cache.capture_record(only_name)[0]['state'])
        for rejected in (row(2, inline, cid='other'), row(2, inline, mid=''), row(2, {'text': 'x'}),
                         row(2, {'mimeType': 'text/html', 'base64': 'YQ=='})):
            self.assertIsNone(rejected)
        card = {'attachments': [{'type': 3100, 'extension': {'payloadV2': {'contents': [
            {'type': 'image', 'data': {'url': 'https://example.invalid/i'}}]}}}]}
        rich = row(3100, card, mid='r')
        self.assertEqual(('dingtalk:g:r', ''), (rich['msg_id'], rich['content']))
        self.assertEqual([{'type': 'media', 'order': 0}], rich['source_blocks'])
        self.assertEqual('missing', self.cache.capture_record(rich)[0]['state'])
        self.assertIsNone(row(3100, card, cid='other'))
