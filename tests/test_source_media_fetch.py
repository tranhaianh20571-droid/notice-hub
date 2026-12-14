"""Synthetic tests only: no external DNS, sockets, account data or platform clients."""
import http.client
import io
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, Mock, call, patch

from PIL import Image

from noticehub.application import source_media as media, source_media_fetch as fetch
from noticehub.ingest.attachments import AttachmentError


HOST = 'gchat.qpic.cn'
URL = 'https://' + HOST + '/img?rkey=synthetic-only'
SID = 'onebot:42:77'


def record(*items):
    return {'source': 'onebot', 'msg_id': SID, 'group_id': '42', 'source_media': list(items)}


def item(url=URL, kind='image'):
    return {'kind': kind, 'url': url}


class Response(io.BytesIO):
    def __init__(self, data=b'', status=200, **headers):
        super().__init__(data)
        self.status, self.headers = status, headers

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enter_patch(patch.object(fetch, '_default_resolver', return_value=['8.8.8.8']))
        self.request = self.enter_patch(patch.object(fetch, '_request'))

    def enter_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_exact_https_hosts_only_before_dns(self):
        for url in (URL.replace('https:', 'http:'), URL.replace(HOST, HOST + '.example'),
                    URL.replace(HOST, 'x.' + HOST), URL.replace(HOST, HOST + '.'),
                    URL.replace(HOST, 'u:p@' + HOST), URL.replace(HOST, '@' + HOST),
                    URL.replace(HOST, HOST + ':444'), URL.replace(HOST, '127.0.0.1'),
                    URL + '#frag', URL + '\r\nX:test', URL + 'x' * 4096, 'file:///synthetic',
                    URL.replace(HOST, HOST + '\\@localhost')):
            with self.subTest(url=url):
                self.assertIsNone(fetch._download(url))
        self.dns.assert_not_called()
        self.request.assert_not_called()
        for host in ('gchat.qpic.cn', 'multimedia.nt.qq.com.cn'):
            self.assertEqual(fetch._host('https://' + host + ':443/x'), host)

    def test_mixed_or_private_dns_never_connects(self):
        for address in ('::1', '192.168.1.1', '169.254.1.2', '100.64.1.1', '::ffff:127.0.0.1',
                        '2002:7f00:1::1', 'ff02::1'):
            with self.subTest(address=address):
                self.dns.return_value = ['8.8.8.8', address]
                with self.assertRaises((AttachmentError, ValueError)):
                    fetch._download(URL)
        self.request.assert_not_called()

    def test_redirects_require_original_host_and_revalidate_dns(self):
        for destination in ('https://multimedia.nt.qq.com.cn/x', '//elsewhere.example/p',
                            'http://' + HOST, 'https://user@' + HOST, '/ok\nbad'):
            with self.subTest(destination=destination):
                self.request.reset_mock()
                self.request.side_effect = [Response(status=302, Location=destination)]
                self.assertIsNone(fetch._download(URL))
                self.assertEqual(self.request.call_count, 1)
        self.request.reset_mock()
        self.dns.side_effect = [['8.8.8.8'], ['127.0.0.1']]
        self.request.side_effect = [Response(status=307, Location='/new')]
        with self.assertRaises((AttachmentError, ValueError)):
            fetch._download(URL)
        self.assertEqual(self.request.call_count, 1)

    def test_relative_redirect_pins_resolved_ips_and_closes_responses(self):
        first, second = Response(status=302, Location='/new'), Response(b'image')
        self.request.side_effect = [first, second]
        self.dns.side_effect = [['8.8.8.8'], ['1.1.1.1']]
        self.assertEqual(fetch._download(URL), b'image')
        self.assertEqual([(c.args[0].ip, c.args[0].request_path) for c in self.request.call_args_list],
                         [('8.8.8.8', '/img?rkey=synthetic-only'), ('1.1.1.1', '/new')])
        self.assertTrue(first.closed and second.closed)

    def test_reject_status_encoding_length_and_truncation(self):
        for response in (Response(b'x', status=403), Response(b'x', **{'Content-Encoding': 'gzip'}),
                         Response(b'x', **{'Content-Length': '-1'}),
                         Response(b'12', **{'Content-Length': '3'}), Response()):
            with self.subTest(headers=response.headers), patch.object(fetch, 'MAX_IMAGE_BYTES', 4):
                self.request.side_effect = [response]
                self.assertIsNone(fetch._download(URL))
                self.assertTrue(response.closed)
        self.request.side_effect = [Response(b'1234', **{'Content-Length': '4'})]
        with patch.object(fetch, 'MAX_IMAGE_BYTES', 4):
            self.assertEqual(fetch._download(URL), b'1234')


    def test_declared_over_limit_skips_body_and_stream_overflow_closes_response(self):
        for length in ('5', '9' * 5000):
            response = Response(b'x', **{'Content-Length': length})
            with patch.object(fetch, 'MAX_IMAGE_BYTES', 4), patch.object(response, 'read1') as read:
                self.request.side_effect = [response]
                self.assertIs(fetch._download(URL), fetch._OVER_LIMIT)
                read.assert_not_called()
                self.assertTrue(response.closed)
        response = Response(b'12345')
        with patch.object(fetch, 'MAX_IMAGE_BYTES', 4):
            self.request.side_effect = [response]
            self.assertIs(fetch._download(URL), fetch._OVER_LIMIT)
            self.assertTrue(response.closed)


class DirectTLSTests(unittest.TestCase):
    def test_connect_by_ip_with_verified_hostname_and_only_origin_form_get(self):
        # Exercise actual http.client request serialization on a fake TLS socket.
        target = fetch._prepare_target(URL, lambda *_: ['8.8.8.8'])
        raw, tls = MagicMock(), MagicMock()
        raw.__enter__.return_value = raw
        tls.__enter__.return_value = tls
        tls.makefile.return_value = io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://private.invalid:9999'}), \
                patch.object(fetch.socket, 'create_connection', return_value=raw) as connect, \
                patch.object(fetch.ssl, 'create_default_context') as context:
            context.return_value.wrap_socket.return_value = tls
            with fetch._request(target, 3) as response:
                self.assertEqual(response.read(), b'ok')
        connect.assert_called_once_with(('8.8.8.8', 443), timeout=3)
        context.return_value.wrap_socket.assert_called_once_with(raw, server_hostname=HOST)
        request = b''.join(c.args[0] for c in tls.sendall.call_args_list)
        self.assertTrue(request.startswith(b'GET /img?rkey=synthetic-only HTTP/1.1\r\n'))
        self.assertIn(b'Host: gchat.qpic.cn\r\n', request)
        self.assertNotIn(b'Authorization:', request)
        self.assertNotIn(b'Cookie:', request)


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = media.SourceMediaCache(tmp.name)

    def test_only_captured_exact_source_kind_original_order_and_missing_slot(self):
        msg = record(item(kind='not-media'), item(kind='sticker'), {'kind': 'image', 'file': URL},
                     dict(item(), bytes=b'invalid'), item(URL + '2', 'animation'))
        rows = self.cache.capture_record(msg)
        by_pos = {row['order']: row for row in rows}
        self.assertNotIn(0, by_pos)
        with patch.object(fetch._DOWNLOADS, 'submit', return_value=True) as submit:
            self.assertEqual(fetch.schedule_source_media(self.cache, msg), 2)
            self.assertEqual(submit.call_args_list, [call(self.cache, SID, by_pos[1]['id'], URL),
                                                     call(self.cache, SID, by_pos[4]['id'], URL + '2')])
            submit.reset_mock()
            bad_rows = [dict(by_pos[1], source_id='onebot:42:78'), dict(by_pos[1], kind='image'),
                        dict(by_pos[1], order=True), dict(by_pos[1], state='ready')]
            self.assertEqual(fetch.schedule_source_media(self.cache, msg, slots=bad_rows), 0)
            for source in ('qqbot', 'dingtalk', 'wechat', 'onebot-attachment'):
                self.assertEqual(fetch.schedule_source_media(self.cache, dict(msg, source=source), slots=rows), 0)
            self.assertEqual(fetch.schedule_source_media(self.cache, dict(msg, group_id='wrong'), slots=rows), 0)
            submit.assert_not_called()

    def test_global_capacity_deduplicates_inflight_and_recovers_from_failure(self):
        queue = fetch._Downloads(capacity=2)
        entered, resume = threading.Event(), threading.Event()
        cache = Mock()
        def download(url):
            if url == URL:
                entered.set()
                resume.wait(5)
                raise OSError(URL)
            return b'success'
        with patch.object(fetch, '_download', side_effect=download), self.assertLogs(fetch._LOG, 'DEBUG') as logs:
            self.assertTrue(queue.submit(cache, SID, 'first', URL))
            self.assertTrue(entered.wait(3))
            worker = queue.worker
            try:
                self.assertFalse(queue.submit(cache, SID, 'first', URL))
                self.assertTrue(queue.submit(cache, SID, 'second', URL + '2'))
                self.assertFalse(queue.submit(cache, SID, 'overflow', URL + '3'))
                cache.complete_missing.assert_not_called()
            finally:
                resume.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(queue.pending)
        self.assertNotIn('synthetic-only', str(logs.output))
        cache.complete_missing.assert_called_once_with(SID, 'second', b'success')
        cache.mark_over_limit.assert_not_called()

    def test_over_limit_result_only_marks_original_missing_slot(self):
        msg = record(item(), item(URL + '2'))
        for mode in ('current', 'deleted', 'recaptured', 'expired'):
            with self.subTest(mode=mode):
                self.cache.release_if_unreferenced([SID])
                rows = self.cache.capture_record(msg)
                original = rows[0]['id']
                if mode in ('deleted', 'recaptured'):
                    self.cache.release_if_unreferenced([SID])
                    if mode == 'recaptured':
                        self.assertNotEqual(self.cache.capture_record(msg)[0]['id'], original)
                clock = patch.object(media.time, 'time', return_value=10**11) if mode == 'expired' else nullcontext()
                # Run one queued job deterministically, using its original capture snapshot.
                queue = fetch._Downloads()
                with patch.object(fetch, '_DOWNLOADS', queue), patch.object(threading.Thread, 'start'), \
                        patch.object(fetch, '_default_resolver', return_value=['8.8.8.8']), \
                        patch.object(fetch, '_request', return_value=Response(**{'Content-Length': str(8 * 1024**2 + 1)})), clock:
                    self.assertEqual(fetch.schedule_source_media(self.cache, msg, slots=rows[:1]), 1)
                    queue._run()
                    actual = [(r['state'], r['reason']) for r in self.cache.list_for_sources([SID])]
                    missing = ('missing', 'no_bytes')
                    expected = {'current': [('over_limit', 'byte_limit'), missing], 'deleted': [],
                                'recaptured': [missing, missing], 'expired': []}
                    self.assertEqual(actual, expected[mode])
                    self.assertIsNone(self.cache.read_for_sources([SID], original))

    def test_delayed_result_cannot_replace_deleted_recaptured_or_expired_slot(self):
        msg = record(item())
        data = io.BytesIO()
        Image.new('RGB', (1, 1)).save(data, format='PNG')
        for mode in ('ready', 'invalid', 'quota', 'deleted', 'recaptured', 'expired'):
            with self.subTest(mode=mode):
                cache = self.cache
                cache.release_if_unreferenced([SID])
                rows = cache.capture_record(msg)
                original = rows[0]['id']
                entered, resume = threading.Event(), threading.Event()
                def download(_url):
                    entered.set()
                    resume.wait(5)
                    return b'<html>bad</html>' if mode == 'invalid' else data.getvalue()
                clock = patch.object(media.time, 'time', return_value=10**11) if mode == 'expired' else nullcontext()
                budget = patch.object(media, 'MAX_BYTES', media.INDEX_RESERVE) if mode == 'quota' else nullcontext()
                with patch.object(fetch, '_download', side_effect=download), clock, budget:
                    self.assertEqual(fetch.schedule_source_media(cache, msg, slots=rows), 1)
                    self.assertTrue(entered.wait(3))
                    worker = fetch._DOWNLOADS.worker
                    try:
                        if mode in ('deleted', 'recaptured'):
                            cache.release_if_unreferenced([SID])
                            if mode == 'recaptured':
                                replacement = cache.capture_record(msg)[0]['id']
                                self.assertNotEqual(original, replacement)
                    finally:
                        resume.set()
                        worker.join(5)
                    self.assertFalse(worker.is_alive())
                    result = cache.read_for_sources([SID], original)
                    states = [r['state'] for r in cache.list_for_sources([SID])]
                    expected = {'ready': ['ready'], 'invalid': ['missing'], 'quota': ['over_limit'],
                                'deleted': [], 'recaptured': ['missing'], 'expired': []}
                    self.assertEqual(states, expected[mode])
                    self.assertEqual(result, ('image/png', data.getvalue()) if mode == 'ready' else None)
