from __future__ import annotations

import tempfile
import unittest

from tests.helpers import make_config
from webhook_to_napcat import internal
from webhook_to_napcat.napcat import DeliveryReport
from webhook_to_napcat.utils import split_text_for_qq


PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO5X2x8AAAAASUVORK5CYII="


def ok(targets):
    return DeliveryReport(results=[{"target": t.to_log(), "ok": True, "response": {"retcode": 0}} for t in targets],
                          chunks=[])


class InlineAttachmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = internal.send_text, internal.send_segments, internal.send_file
        self.calls: list[tuple[str, object]] = []
        internal.send_text = lambda cfg, text, targets: (self.calls.append(("text", text)), ok(targets))[1]
        internal.send_segments = lambda cfg, segments, targets: (self.calls.append(("segments", segments)), ok(targets))[1]
        internal.send_file = lambda cfg, path, name, targets: (self.calls.append(("file", name)), ok(targets))[1]

    def tearDown(self) -> None:
        internal.send_text, internal.send_segments, internal.send_file = self.saved

    def payload(self, summary: str, attachments: list) -> dict:
        return {"notification_id": "ito:inline:1", "program_id": "ito", "program_name": "ITO",
                "targets": [{"type": "group", "id": "456"}], "summary": summary,
                "sent_at": "2026-12-15T06:24:14Z", "attachments": attachments}

    def send(self, payload: dict, **config):
        with tempfile.TemporaryDirectory() as media_dir:
            return internal.handle_internal_notification(
                make_config(media_dir=media_dir, public_media_dir=media_dir, **config), payload,
                request_id="req-inline", request_meta={"path": "/webhook"}, auth={})

    def test_placeholder_becomes_an_image_inside_the_text_message(self) -> None:
        image = {"type": "image", "file_name": "mua.png", "mime_type": "image/png", "base64": PNG_BASE64,
                 "caption": "mua~"}
        result = self.send(self.payload("14:24:14  贝拉kira: {{attachment:0}}\n14:24:40  贝拉kira: 拜拜~", [image]))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.body["state"], "forwarded")
        self.assertEqual(result.body["attachment_failures"], 0)
        self.assertEqual(len(self.calls), 1)          # one message; the image is not sent again on its own
        kind, segments = self.calls[0]
        self.assertEqual(kind, "segments")
        self.assertEqual([s["type"] for s in segments], ["text", "image", "text"])
        self.assertEqual(segments[0]["data"]["text"], "14:24:14  贝拉kira: ")
        self.assertTrue(segments[1]["data"]["file"].startswith("base64://"))
        self.assertEqual(segments[2]["data"]["text"], "\n14:24:40  贝拉kira: 拜拜~")

    def test_one_attachment_can_appear_several_times(self) -> None:
        image = {"type": "image", "file_name": "a.png", "mime_type": "image/png", "base64": PNG_BASE64}
        self.send(self.payload("A {{attachment:0}}\nB {{attachment:0}}", [image]))
        self.assertEqual([s["type"] for s in self.calls[0][1]], ["text", "image", "text", "image"])

    def test_an_unusable_attachment_falls_back_to_its_caption(self) -> None:
        broken = {"type": "image", "file_name": "x.png", "mime_type": "image/png", "base64": "%%%", "caption": "mua~"}
        result = self.send(self.payload("贝拉kira: {{attachment:0}} {{attachment:5}}", [broken]))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.body["attachment_failures"], 2)
        self.assertEqual(self.calls, [("segments", [{"type": "text", "data": {"text": "贝拉kira: [mua~] [图片]"}}])])

    def test_unreferenced_attachments_are_still_sent_after_the_text(self) -> None:
        inline = {"type": "image", "file_name": "a.png", "mime_type": "image/png", "base64": PNG_BASE64}
        extra = {"type": "log", "file_name": "run.txt", "mime_type": "text/plain", "base64": "bG9n"}
        self.send(self.payload("看图 {{attachment:0}}", [inline, extra]))
        self.assertEqual([kind for kind, _ in self.calls], ["segments", "file"])

    def test_summaries_without_placeholders_are_unchanged(self) -> None:
        image = {"type": "image", "file_name": "a.png", "mime_type": "image/png", "base64": PNG_BASE64}
        self.send(self.payload("ITO\n状态：完成", [image]))
        self.assertEqual(self.calls[0], ("text", "ITO\n状态：完成"))
        self.assertEqual(self.calls[1][0], "segments")
        self.assertEqual([s["type"] for s in self.calls[1][1]], ["image"])


class SplitSummaryTest(unittest.TestCase):
    def test_without_placeholders_it_matches_the_original_splitter(self) -> None:
        text = "\n".join(f"第{i}行 " + "字" * 30 for i in range(40))
        self.assertEqual(internal.split_summary(text, 280, outbound_limit=5000),
                         split_text_for_qq(text, 280, outbound_limit=5000))

    def test_placeholders_stay_whole_and_do_not_count_as_text(self) -> None:
        line = "12:00:00  贝拉kira: {{attachment:0}}"
        chunks = internal.split_summary("\n".join([line] * 20), 60, outbound_limit=5000)
        self.assertTrue(all(c.count("{{attachment:0}}") == c.count("{{") for c in chunks))
        self.assertEqual(sum(c.count("{{attachment:0}}") for c in chunks), 20)
        self.assertTrue(all(len(internal.INLINE_ATTACHMENT_RE.sub("", c)) <= 60 for c in chunks))

    def test_each_message_holds_a_bounded_number_of_images(self) -> None:
        summary = "\n".join("{{attachment:0}}" for _ in range(25))
        chunks = internal.split_summary(summary, 3000, outbound_limit=5000)
        self.assertEqual([c.count("{{") for c in chunks], [10, 10, 5])


if __name__ == "__main__":
    unittest.main()
