"""HTTP checks with a temporary store; no platform session or live inbox."""
import http.client
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from noticehub.application.source_media import SourceMediaCache
from noticehub.infrastructure.sqlite.store import Store
from noticehub.platform.config import Settings
from noticehub.web.webapp import TaskWebServer


class MediaHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / 'digest.sqlite3')
        settings = Settings(data_dir=root, web_host='127.0.0.1', web_port=0, web_token='test-only')
        server = TaskWebServer(settings, self.store)
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        self.port = server.server.server_address[1]
        self.cache = SourceMediaCache(root)

    def request(self, method, path, *, authorized=True, payload=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            headers = {'Content-Type': 'application/json'}
            if authorized:
                headers['X-Token'] = 'test-only'
            conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
            response = conn.getresponse()
            return response.status, response.getheader('Content-Type'), response.read()
        finally:
            conn.close()

    def add(self, suffix, color):
        message = 'onebot:fixture:' + suffix
        self.store.insert_message(msg_id=message, group_id='fixture', content='同一段通知', source='onebot')
        image = io.BytesIO()
        Image.new('RGB', (12, 8), color).save(image, format='PNG')
        data = image.getvalue()
        self.cache.capture_record({'source': 'onebot', 'group_id': 'fixture', 'msg_id': message,
                                   'source_blocks': [{'type': 'text', 'text': '看图'}, {'type': 'media', 'order': 0},
                                                     {'type': 'text', 'text': '请按时提交'}],
                                   'source_media': [{'kind': 'image', 'bytes': data}]})
        task_id = self.store.upsert_task(task_key=message, summary='同一段通知', groups=['fixture'])
        return message, task_id, self.cache.list_for_sources([message])[0]['id'], data

    def test_exact_source_delete_and_authorization(self):
        m1, a, img1, data1 = self.add('101', 'red')
        _, b, img2, data2 = self.add('102', 'blue')
        url = f'/api/tasks/{a}/media/{img1}'
        delete = f'/api/tasks/{a}/delete-source'
        self.assertEqual(self.request('GET', url, authorized=False)[0], 401)
        self.assertEqual(self.request('POST', delete, authorized=False, payload={})[0], 401)
        self.assertEqual(self.request('GET', url), (200, 'image/png', data1))
        self.assertEqual(self.request('GET', f'/api/tasks/{b}/media/{img1}')[0], 404)
        status, _, raw = self.request('GET', '/api/tasks')
        self.assertEqual(status, 200)
        board = json.loads(raw)
        self.assertTrue(board['capabilities']['delete_source_task'])
        row = next(row for row in board['later'] if row['id'] == a)
        self.assertEqual(row['source_media'][0]['id'], img1)
        group, = row['source_blocks']
        self.assertEqual(group['source_id'], m1)
        self.assertEqual([block['type'] for block in group['blocks']], ['text', 'media', 'text'])
        self.assertEqual(group['blocks'][1]['id'], img1)
        for _ in range(2):
            status, _, raw = self.request('POST', delete, payload={})
            self.assertEqual(status, 200, raw)
            self.assertTrue(json.loads(raw)['deleted'])
            self.assertFalse(json.loads(raw)['cleanup_pending'])
        self.assertEqual(self.request('GET', url)[0], 404)
        self.assertFalse(self.cache.read_for_sources([m1], img1))
        self.assertEqual(self.request('GET', f'/api/tasks/{b}/media/{img2}'), (200, 'image/png', data2))
