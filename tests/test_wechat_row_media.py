"""Media normalization at the decoded SQLite row boundary; no client or service access."""

import base64
import io
import json
import unittest

from PIL import Image

from noticehub.receivers import wechat_receiver as wr
from tests.test_wechat_receiver import GROUP, build_message_db


def _image(fmt):
    out = io.BytesIO()
    with Image.new("RGB", (2, 2), "red") as image:
        image.save(out, format=fmt)
    return out.getvalue()


class WeChatRowMediaTests(unittest.TestCase):
    def read_rows(self, *messages):
        rows = [(i, typ, 2, 100, payload) for i, (typ, payload) in enumerate(messages, 1)]
        return wr.read_messages_from_db(build_message_db(GROUP, rows), {GROUP})

    def test_standalone_inline_images_never_attach_to_neighboring_text(self):
        png, gif = _image("PNG"), _image("GIF")
        records = self.read_rows((1, "before"), (3, png), (47, gif), (1, "after"))
        self.assertEqual([r['msg_id'] for r in records], [f'wechat:{GROUP}:{i}' for i in range(1, 5)])
        self.assertEqual([r['content'] for r in records], ['before', '', '', 'after'])
        self.assertNotIn('source_media', records[0])
        self.assertNotIn('source_media', records[3])
        for record, kind, blob in [(records[1], 'image', png), (records[2], 'animation', gif)]:
            self.assertNotIn('source_blocks', record)
            item, = record['source_media']
            self.assertEqual(item['kind'], kind)
            self.assertEqual(base64.b64decode(item['base64'], validate=True), blob)

    def test_xml_caption_and_order_belong_to_this_message_only(self):
        png = base64.b64encode(_image('PNG')).decode('ascii')
        record, other = self.read_rows((1, f'wxid_demo:\n<msg><text>review draft</text>'
                                           f'<emoji base64="{png}"/><img md5="opaque"/>'
                                           '<quote><gif/></quote></msg>'.encode()),
                                       (1, 'review another draft'))
        self.assertEqual(record['msg_id'], f'wechat:{GROUP}:1')
        self.assertEqual(record['content'], 'review draft')
        self.assertEqual(record['source_media'], [{'kind': 'sticker', 'base64': png},
                                                  {'kind': 'image', 'status': 'missing'}])
        self.assertNotIn('source_media', other)

    def test_identifiers_paths_and_unsupported_data_are_missing_without_task_text(self):
        cases = [(3, '<msg><img cdnmidimgurl="https://example.invalid/img"/></msg>', 'image'),
                 (47, 'wxid_demo:\n<msg><emoji md5="opaque"/></msg>', 'sticker'),
                 (47, '<msg><gif base64="invalid!"/></msg>', 'animation'),
                 (3, 'C:/fake/unavailable.png', 'image'), (3, b'\xff\x00opaque', 'image')]
        records = self.read_rows(*[(typ, payload) for typ, payload, _ in cases])
        self.assertEqual(len(records), len(cases))
        for i, (r, (_, _, kind)) in enumerate(zip(records, cases), 1):
            self.assertEqual(r['msg_id'], f'wechat:{GROUP}:{i}')
            self.assertEqual(r['content'], '')
            self.assertEqual(r['source_media'], [{'kind': kind, 'status': 'missing'}])

    def test_explicit_payload_cannot_override_row_identity(self):
        gif = base64.b64encode(_image('GIF')).decode('ascii')
        payload = json.dumps({'msg_id': f'wechat:{GROUP}:2', 'content': 'send slides',
                              'source_media': [{'kind': 'animation', 'base64': gif}]})
        record, other = self.read_rows((3, payload), (1, 'different message'))
        self.assertEqual(record['msg_id'], f'wechat:{GROUP}:1')
        self.assertEqual(record['content'], 'send slides')
        self.assertEqual(record['source_media'], [{'kind': 'animation', 'base64': gif}])
        self.assertNotIn('source_media', other)
        self.assertNotIn('source_blocks', record)  # Caption + a list does not specify layout.

    def test_mixed_xml_preserves_direct_text_and_media_slots(self):
        xml = ('<msg>first <img/> second <quote><text>not ours</text><img/></quote>'
               '<emoji/><caption> last</caption></msg>')
        record, = self.read_rows((3, xml))
        self.assertEqual(record['source_blocks'], [
            {'type': 'text', 'text': 'first '}, {'type': 'media', 'order': 0},
            {'type': 'text', 'text': ' second '}, {'type': 'media', 'order': 1},
            {'type': 'text', 'text': ' last'}])
        self.assertEqual(record['content'], 'first  second  last')
        self.assertEqual([m['kind'] for m in record['source_media']], ['image', 'sticker'])

    def test_normalized_layout_uses_explicit_order_not_array_position(self):
        media = [{'kind': 'image'}, {'kind': 'sticker'}]
        blocks = [{'type': 'media', 'order': 1}, {'type': 'text', 'text': 'between'},
                  {'type': 'media', 'order': 0}]
        record, = self.read_rows((1, json.dumps({'source_media': media, 'source_blocks': blocks})))
        self.assertEqual(record['content'], 'between')
        self.assertEqual(record['source_blocks'], blocks)
        self.assertEqual(record['source_media'][record['source_blocks'][0]['order']]['kind'], 'sticker')

    def test_unreliable_layout_falls_back_without_guessing_or_reindexing(self):
        for entries, orders in [(['image', 'sticker'], [0]), (['image', 'sticker'], [0, 0]),
                                (['image'], [True]), (['image'], [1]), (['unknown', 'image'], [0])]:
            with self.subTest(entries=entries, orders=orders):
                blocks = [{'type': 'text', 'text': 'untrusted'}]
                blocks.extend({'type': 'media', 'order': pos} for pos in orders)
                record, = self.read_rows((3, json.dumps({'source_blocks': blocks, 'content': 'caption',
                                          'source_media': [{'kind': kind} for kind in entries]})))
                self.assertEqual(record['content'], 'caption')
                self.assertIn('source_media', record)
                self.assertNotIn('source_blocks', record)

    def test_media_identity_isolated_across_shards_even_when_read_separately(self):
        def read(shard, typ, payload):
            db = build_message_db(GROUP, [(5, typ, 2, 100, payload)])
            return wr.read_messages_from_db(db, {GROUP}, shard_name=shard)[0]

        first = read('message_0.db', 3, '<msg><text>a</text><img/></msg>')
        second = read('message_1.db', 47, '<msg><emoji/><text>b</text></msg>')
        text = read('message_2.db', 1, 'independent')
        self.assertEqual({r['msg_id'] for r in (first, second, text)},
                         {f'wechat:{GROUP}:message_0.db:5', f'wechat:{GROUP}:message_1.db:5',
                          f'wechat:{GROUP}:5'})
        self.assertNotIn('source_media', text)
        self.assertEqual(first['source_media'][0]['kind'], 'image')
        self.assertEqual(second['source_media'][0]['kind'], 'sticker')
        replay = read('message_1.db', 47, '<msg><emoji/><text>b</text></msg>')
        self.assertEqual(second, replay)
        unknown = read('unrecognized', 3, '<msg><text>caption</text><img/></msg>')
        self.assertEqual(unknown['content'], 'caption')
        self.assertNotIn('source_media', unknown)
        self.assertNotIn('source_blocks', unknown)

    def test_truncated_signature_skipped_but_cursor_advances(self):
        updates = {}
        blob = build_message_db(GROUP, [(1, 3, 2, 100, b'\x89PNG\r\n')])
        self.assertEqual(wr.read_messages_from_db(blob, {GROUP}, rowid_updates=updates), [])
        self.assertEqual(updates, {GROUP: 1})
