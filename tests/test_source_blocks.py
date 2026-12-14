import json
import sqlite3
import unittest
from contextlib import closing

from noticehub.application.source_blocks import (
    delete_blocks, dingtalk_source_blocks, init_blocks, list_blocks,
    onebot_source_blocks, safe_card_target, save_blocks,
)
from noticehub.receivers.media_intake import dingtalk_media, onebot_media


def segment(kind, **data):
    return {'type': kind, 'data': data}


def text(value):
    return {'type': 'text', 'text': value}


def media(order):
    return {'type': 'media', 'order': order}


class OrderedSourceBlocksTest(unittest.TestCase):
    def test_onebot_tracks_real_slots_and_preserves_spaces_and_newlines(self):
        segments = [segment('text', text='任务： '), segment('at', name='同学'),
                    segment('face', id='1'), {'type': 'image', 'data': 'bad'},
                    segment('text', text='\n见图 '), segment('image', url='https://img.example/?sig=fake'),
                    segment('mface'), segment('animation'), segment('text', text=' 完。')]
        blocks = onebot_source_blocks(segments)
        self.assertEqual([text('任务： @同学'), media(0), text('\n见图 '), media(1),
                          media(2), media(3), text(' 完。')], blocks)
        slots = onebot_media({'message_id': '123', 'message': segments})
        self.assertEqual(['sticker', 'image', 'sticker', 'animation'], [s['kind'] for s in slots])
        self.assertNotIn('img.example', repr(blocks))

    def test_forward_or_reply_is_not_the_current_message(self):
        segments = [segment('reply', text='not mine'), segment('forward', content=[segment('image')]),
                    segment('file', file='https://img.example/doc?sig=fake'), segment('image')]
        self.assertEqual([text('[合并转发][文件]'), media(0)], onebot_source_blocks(segments))
        self.assertEqual([], onebot_source_blocks('[CQ:image,url=https://img.example]'))

    def test_qq_card_target_is_explicit_and_not_extracted_from_title_or_preview(self):
        target = 'https://docs.example/document?id=123'
        meta = {'news': {'title': '报名表', 'jumpUrl': target, 'preview': 'https://img.example/preview'}}
        blocks = onebot_source_blocks([segment('json', data=json.dumps({'meta': meta})),
                                      segment('json', data={'meta': {'detail_1': {'title': '小程序', 'qqdocurl': target}}}),
                                      segment('share', title='入口', url=target),
                                      segment('json', data={'meta': {'news': {'title': target, 'preview': target}}}),
                                      segment('json', data={'meta': {'news': {'title': '链接', 'jumpUrl': 'file:///x'}}}),
                                      segment('json', data='{')])
        self.assertEqual([target, target, target, None, None, None], [b.get('url') for b in blocks])
        self.assertNotIn('preview', repr(blocks))

    def test_dingtalk_walks_markdown_items_and_outer_blocks_in_cache_order(self):
        token = 'not-a-real-signature'
        image = segment('picture', url='https://img.example/?sig=' + token)
        rich = {'contents': [{'type': 'markdown', 'text': {'items': [segment('text', text='开始'),
                            image, segment('newLine'), segment('text', text='继续'), segment('emoji')]}},
                            segment('animation')]}
        target = 'https://docs.example/form'
        content = json.dumps({'attachments': [
            {'type': 3100, 'extension': json.dumps({'desc': '不完整', 'payloadV2': json.dumps(rich)})},
            {'type': 1200, 'extension': {'replyContent': '填写', 'linkUrl': target}},
            {'type': 1200, 'extension': {'desc': '仅标题', 'preview': target}},
            {'type': 3100, 'extension': {'desc': '说明'}}]})
        expected = [text('开始'), media(0), text('\n继续'), media(1), media(2),
                    {'type': 'card', 'text': '填写', 'url': target},
                    {'type': 'card', 'text': '仅标题'}, {'type': 'card', 'text': '说明'}]
        self.assertEqual(expected, dingtalk_source_blocks(content, 3100))
        self.assertEqual(['image', 'sticker', 'animation'], [s['kind'] for s in dingtalk_media(content, 3100)])
        self.assertNotIn(token, repr(expected))
        self.assertEqual([], dingtalk_source_blocks(content, 1))
        self.assertEqual([], dingtalk_source_blocks('invalid', 3100))

    def test_unsafe_card_destinations_are_omitted_not_rewritten(self):
        for value in ('javascript:alert(1)', 'file:///tmp/fake', '//example.org/x', '/relative',
                      'https://user:pw@example.org', 'http://127.1/', 'http://[::1]/',
                      'https://example.org:99999/a', 'https://example.org\\@other.example/',
                      'https://example.org/%0aX', 'https://example.org/img?X-Amz-Signature=abc',
                      'https://example.org/doc?access_token=abc', 'https://example.org/#token=fake'):
            with self.subTest(value=value):
                self.assertEqual('', safe_card_target(value))
        self.assertEqual('http://docs.example/n', safe_card_target('http://docs.example/n'))

    def test_credentials_and_signed_links_are_not_kept_in_text_or_title(self):
        parts = [segment('text', text='https://user:fake@host.example/img '),
                 segment('text', text='https://img.example/download?si'), segment('text', text='g=fake'),
                 segment('share', title='Authorization: Bearer fake', url='https://img.example/im?sig=fake')]
        blocks = onebot_source_blocks(parts)
        self.assertTrue(blocks)
        self.assertNotIn('fake', repr(blocks))
        self.assertNotIn('img.example', repr(blocks))

    def test_persistence_authorizes_groups_and_binds_slots_by_sid_and_order_only(self):
        with closing(sqlite3.connect(':memory:')) as db:
            init_blocks(db)
            one, two, unrelated = 'onebot:1:7', 'onebot:2:7', 'onebot:3:7'
            save_blocks(db, one, [text('第一群'), dict(media(0), id='do-not-trust', url='signed-secret'), media(1)])
            save_blocks(db, two, [media(0), text('第二群')])
            save_blocks(db, unrelated, [text('其他待办')])
            save_blocks(db, one, [text('重复上报不得覆盖')])
            rows = [{'source_id': unrelated, 'order': 0, 'id': 'f' * 64},
                    {'source_id': two, 'order': 0, 'id': 'b' * 64},
                    {'source_id': one, 'order': 1, 'id': 'a' * 64}]
            self.assertEqual([{'source_id': one, 'blocks': [text('第一群'), media(0), dict(media(1), id='a' * 64)]},
                              {'source_id': two, 'blocks': [dict(media(0), id='b' * 64), text('第二群')]}],
                             list_blocks(db, [one, two, one], rows))
            persisted = db.execute('SELECT body FROM source_blocks WHERE sid=?', (one,)).fetchone()[0]
            self.assertNotIn('signed-secret', persisted)
            self.assertNotIn('do-not-trust', persisted)
            delete_blocks(db, one)
            self.assertEqual([], list_blocks(db, [one], rows))
            self.assertEqual([two], [group['source_id'] for group in list_blocks(db, [two], rows)])

    def test_invalid_or_oversized_body_falls_back_to_legacy_view(self):
        self.assertEqual([], onebot_source_blocks([segment('text', text='长' * 40_000)]))
        with closing(sqlite3.connect(':memory:')) as db:
            init_blocks(db)
            db.execute('INSERT INTO source_blocks VALUES (?,?)', ('onebot:2:7', '{'))
            self.assertEqual([], list_blocks(db, ['onebot:2:7'], []))


if __name__ == '__main__':
    unittest.main()
