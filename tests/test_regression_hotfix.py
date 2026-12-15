import base64
import http.client
import json
import socket
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from webhook_to_napcat.config import parse_args
from webhook_to_napcat.server import WebhookHandler, parse_body


class FakeNapcat(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.messages.append(body['message'])
        response = b'{"status":"ok","retcode":0,"data":{"message_id":1}}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class QuietWebhook(WebhookHandler):
    def log_message(self, *args):
        pass


class Regression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.napcat = ThreadingHTTPServer(('127.0.0.1', 0), FakeNapcat)
        self.napcat.messages = []
        self.webhook = ThreadingHTTPServer(('127.0.0.1', 0), QuietWebhook)
        self.webhook.cfg = replace(parse_args([]), secret='', private=1, group=None,
            napcat_token='', napcat_base_url=f'http://127.0.0.1:{self.napcat.server_port}',
            log_dir=self.temp.name + '/logs', media_dir=self.temp.name + '/media',
            public_media_dir=self.temp.name + '/media', chunk_size=280,
            outbound_text_max_chars=5000)
        for server in [self.napcat, self.webhook]:
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def tearDown(self):
        for server in [self.webhook, self.napcat]:
            server.shutdown()
            server.server_close()
        self.temp.cleanup()

    def post(self, body):
        conn = http.client.HTTPConnection('127.0.0.1', self.webhook.server_port, timeout=5)
        conn.request('POST', '/webhook', body=body,
                     headers={'Content-Type': 'application/json; charset=utf-8'})
        response = conn.getresponse()
        result = response.status, json.loads(response.read())
        conn.close()
        return result

    def partial(self, body, expected):
        with socket.create_connection(('127.0.0.1', self.webhook.server_port), timeout=5) as sock:
            headers = (f'POST /webhook HTTP/1.0\r\nContent-Type: application/json\r\n'
                       f'Content-Length: {expected}\r\n\r\n').encode()
            sock.sendall(headers + body)
            sock.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, json.loads(response.read())

    def test_partial_body_is_rejected_without_delivery_or_base64_log(self):
        body = b'{"program_id":"ito","base64":"' + b'A' * 50000
        status, receipt = self.partial(body, len(body) + 100)
        self.assertEqual((status, receipt['error']), (400, 'incomplete_body'))
        self.assertEqual(self.napcat.messages, [])
        logs = ''.join(p.read_text() for p in Path(self.temp.name, 'logs').glob('*.jsonl'))
        self.assertIn('received_bytes', logs)
        self.assertNotIn('AAAA', logs)

    def test_complete_invalid_json_is_rejected_without_delivery(self):
        status, receipt = self.post(b'{"program_id":"ito","base64":"' + b'A' * 50000)
        self.assertEqual((status, receipt['error']), (400, 'invalid_json'))
        self.assertEqual(self.napcat.messages, [])

    def test_internal_text_limit_image_and_retry_dedup(self):
        payload = {'notification_id': 'regression-limit-image', 'program_id': 'ito',
            'program_name': 'test', 'targets': [{'type': 'user', 'id': '1'}],
            'summary': '正文' * 4000, 'sent_at': '2026-10-08T14:27:05Z',
            'attachments': [{'type': 'image', 'file_name': 'cover.png',
                'mime_type': 'image/png', 'base64': base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'\0' * 100).decode()}]}
        body = json.dumps(payload, ensure_ascii=False).encode()
        status, receipt = self.post(body)
        self.assertEqual(status, 200)
        self.assertEqual(receipt['attachment_failures'], 0)
        texts = [s['data']['text'] for m in self.napcat.messages for s in m if s['type'] == 'text']
        self.assertLessEqual(sum(map(len, texts)), 5000)
        self.assertTrue(all(len(t) <= 280 for t in texts))
        self.assertIn('message truncated', ''.join(texts))
        self.assertEqual(self.napcat.messages[-1][0]['type'], 'image')
        count = len(self.napcat.messages)
        status, receipt = self.post(body)
        self.assertEqual(status, 200)
        self.assertTrue(receipt['duplicate'])
        self.assertEqual(len(self.napcat.messages), count)

    def test_json_null_remains_a_valid_json_value(self):
        self.assertIsNone(parse_body('application/json', b'null'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
