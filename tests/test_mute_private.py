"""NAPCAT_MUTE_PRIVATE_QQ: nothing reaches the private QQ, everything else is unchanged."""
import http.client
import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from webhook_to_napcat.config import parse_args
from webhook_to_napcat.server import WebhookHandler


ME = 10001
PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO5X2x8AAAAASUVORK5CYII="


class FakeNapcat(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append((self.path, body))
        response = b'{"status":"ok","retcode":0,"data":{"message_id":1}}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class QuietWebhook(WebhookHandler):
    def log_message(self, *args):
        pass


def ito(notification_id, *targets, attachments=()):
    return {"notification_id": notification_id, "program_id": "ito", "program_name": "BiliUploadAuto",
            "targets": [{"type": kind, "id": str(target)} for kind, target in targets],
            "summary": "上传完成", "sent_at": "2026-12-15T06:24:14Z", "attachments": list(attachments)}


class MutePrivateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.napcat = ThreadingHTTPServer(('127.0.0.1', 0), FakeNapcat)
        self.napcat.calls = []
        self.webhook = ThreadingHTTPServer(('127.0.0.1', 0), QuietWebhook)
        self.configure(mute_private=True)
        for server in [self.napcat, self.webhook]:
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def configure(self, **changes):
        base = dict(secret='', private=ME, group=None, napcat_token='',
            napcat_base_url=f'http://127.0.0.1:{self.napcat.server_port}',
            log_dir=self.temp.name + '/logs', media_dir=self.temp.name + '/media',
            public_media_dir=self.temp.name + '/media')
        self.webhook.cfg = replace(parse_args([]), **{**base, **changes})

    def tearDown(self):
        for server in [self.webhook, self.napcat]:
            server.shutdown()
            server.server_close()
        self.temp.cleanup()

    def post(self, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.webhook.server_port, timeout=5)
        conn.request('POST', '/webhook', body=json.dumps(payload).encode(),
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        result = response.status, json.loads(response.read())
        conn.close()
        return result

    def log(self, bucket):
        return [json.loads(line) for path in Path(self.temp.name, 'logs').glob(f'{bucket}-*.jsonl')
                for line in path.read_text().splitlines()]

    def test_muted_only_target_sends_nothing_and_producers_still_see_success(self):
        status, receipt = self.post(ito("n1", ("user", ME), attachments=[
            {"type": "image", "file_name": "a.png", "mime_type": "image/png", "base64": PNG_BASE64}]))
        self.assertEqual(self.napcat.calls, [])
        self.assertEqual(status, 200)
        # The receipt check used by BiliUploadAuto, the collector and bwus scripts.
        self.assertEqual((receipt["state"], receipt["ok"], receipt["text_failed"], receipt["text_uncertain"]),
                         ("forwarded", True, 0, 0))
        self.assertGreater(receipt["text_confirmed"], 0)
        self.assertEqual((receipt["text_muted"], receipt["deliveries"], receipt["attachment_failures"]), (1, 0, 0))

    def test_request_log_is_unchanged_for_the_telegram_bridge(self):
        payload = ito("n2", ("user", ME))
        self.post(payload)
        muted = self.log('requests')[-1]
        self.configure(mute_private=False)
        self.post({**payload, "notification_id": "n3"})
        normal = self.log('requests')[-1]
        self.assertEqual(len(self.napcat.calls), 1)          # the unmuted request did reach QQ
        for record in (muted, normal):
            for key in ("ts", "request_id"):
                record.pop(key)
            record["request"]["payload"].pop("notification_id")
            record["request"]["payload_summary"] = None
            record["request"]["content_length"] = None
            record["request"]["headers"] = None
        self.assertEqual(muted, normal)
        self.assertEqual(muted["outcome"], "accepted")
        self.assertIn({"type": "user", "id": str(ME)}, muted["request"]["payload"]["targets"])
        self.assertEqual(muted["target"], {"private": ME, "group": None})

    def test_other_targets_are_still_delivered(self):
        status, receipt = self.post(ito("n4", ("user", ME), ("group", 752748950), ("user", 42)))
        self.assertEqual((status, receipt["state"], receipt["text_muted"], receipt["deliveries"]),
                         (200, "forwarded", 1, 2))
        self.assertEqual(sorted((path, body.get("group_id") or body.get("user_id")) for path, body in self.napcat.calls),
                         [("/send_group_msg", 752748950), ("/send_private_msg", 42)])

    def test_unknown_route_to_muted_default_target_is_accepted_without_sending(self):
        status, body = self.post({"event": "disk full"})
        self.assertEqual((status, body["ok"], body["muted"], body["deliveries"]), (200, True, 1, 0))
        self.assertEqual(self.napcat.calls, [])
        self.assertEqual(self.log('messages')[-1]["outcome"], "muted")

    def test_unknown_route_still_reaches_the_group(self):
        self.configure(mute_private=True, group=752748950)
        status, body = self.post({"event": "disk full"})
        self.assertEqual((status, body["muted"], body["deliveries"]), (200, 1, 1))
        self.assertEqual([path for path, _ in self.napcat.calls], ["/send_group_msg"])

    def test_turning_the_switch_off_restores_private_delivery(self):
        self.configure(mute_private=False)
        status, receipt = self.post(ito("n5", ("user", ME)))
        self.assertEqual((status, receipt["text_muted"], receipt["deliveries"]), (200, 0, 1))
        self.assertEqual([path for path, _ in self.napcat.calls], ["/send_private_msg"])


class MuteConfigTest(unittest.TestCase):
    def parse(self, env, argv=()):
        with mock.patch.dict(os.environ, env, clear=True):
            return parse_args(list(argv))

    def test_env_switch(self):
        self.assertFalse(self.parse({"NAPCAT_PRIVATE_QQ": str(ME)}).mute_private)
        for value in ("true", "1", "yes", "on", "TRUE"):
            self.assertTrue(self.parse({"NAPCAT_PRIVATE_QQ": str(ME), "NAPCAT_MUTE_PRIVATE_QQ": value}).mute_private)
        for value in ("false", "0", "no", "off", ""):
            self.assertFalse(self.parse({"NAPCAT_PRIVATE_QQ": str(ME), "NAPCAT_MUTE_PRIVATE_QQ": value}).mute_private)

    def test_command_line_overrides_env(self):
        env = {"NAPCAT_PRIVATE_QQ": str(ME), "NAPCAT_MUTE_PRIVATE_QQ": "true"}
        self.assertFalse(self.parse(env, ["--no-mute-private-qq"]).mute_private)
        self.assertTrue(self.parse({"NAPCAT_PRIVATE_QQ": str(ME)}, ["--mute-private-qq"]).mute_private)

    def test_invalid_or_meaningless_settings_refuse_to_start(self):
        with mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                self.parse({"NAPCAT_PRIVATE_QQ": str(ME), "NAPCAT_MUTE_PRIVATE_QQ": "maybe"})
            with self.assertRaises(SystemExit):
                self.parse({"NAPCAT_MUTE_PRIVATE_QQ": "true"})

    def test_only_the_configured_private_qq_is_muted(self):
        cfg = self.parse({"NAPCAT_PRIVATE_QQ": str(ME), "NAPCAT_MUTE_PRIVATE_QQ": "true"})
        self.assertTrue(cfg.mutes("private", ME))
        self.assertFalse(cfg.mutes("private", 42))
        self.assertFalse(cfg.mutes("group", ME))


if __name__ == "__main__":
    unittest.main()
