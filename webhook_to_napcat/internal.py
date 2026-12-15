from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from .config import Config
from .logs import append_error_log, append_message_log
from .media import PersistedMedia, decode_base64_media, file_to_base64_uri, save_media_bytes, sanitize_for_log
from .napcat import image_segment, parse_internal_targets, send_file, send_segments, send_text
from .utils import now_iso, safe_int, split_text_for_qq, truncate_text
from .delivery_store import DeliveryBusy, DeliveryConflict, DeliveryStore


REQUIRED_FIELDS = {
    "notification_id",
    "program_id",
    "program_name",
    "targets",
    "summary",
    "sent_at",
    "attachments",
}


# `{{attachment:N}}` in a summary places image attachment N inline at that point.
INLINE_ATTACHMENT_RE = re.compile(r"\{\{attachment:(\d+)\}\}")
MAX_INLINE_IMAGES_PER_MESSAGE = 10


@dataclass(frozen=True)
class HandlerResult:
    status_code: int
    body: dict[str, Any]


def is_internal_notification(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("program_id") == "ito"


def validate_internal_payload(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    payload_keys = set(payload.keys())
    missing = sorted(REQUIRED_FIELDS - payload_keys)
    unexpected = sorted(payload_keys - REQUIRED_FIELDS)
    if missing:
        errors.append("missing_fields:" + ",".join(missing))
    if unexpected:
        errors.append("unexpected_fields:" + ",".join(unexpected))
    if not isinstance(payload.get("notification_id"), str) or not payload.get("notification_id", "").strip():
        errors.append("notification_id_invalid")
    if payload.get("program_id") != "ito":
        errors.append("program_id_invalid")
    if not isinstance(payload.get("program_name"), str) or not payload.get("program_name", "").strip():
        errors.append("program_name_invalid")
    if not isinstance(payload.get("targets"), list):
        errors.append("targets_invalid")
    if not isinstance(payload.get("summary"), str) or not payload.get("summary", "").strip():
        errors.append("summary_invalid")
    if not isinstance(payload.get("sent_at"), str) or not payload.get("sent_at", "").strip():
        errors.append("sent_at_invalid")
    try:
        stamp = datetime.fromisoformat(str(payload.get('sent_at', '')).replace('Z', '+00:00'))
        if stamp.utcoffset() != timedelta(0):
            errors.append('sent_at_not_utc')
    except ValueError:
        errors.append('sent_at_invalid')
    if not isinstance(payload.get("attachments"), list):
        errors.append("attachments_invalid")
    if isinstance(payload.get("targets"), list):
        for index, target in enumerate(payload["targets"]):
            if not isinstance(target, dict):
                errors.append(f"target_{index}_not_object")
                continue
            target_type = str(target.get("type") or "").strip().lower()
            target_id = target.get("id")
            target_id_text = str(target_id or "").strip()
            if target_type not in {"user", "group"}:
                errors.append(f"target_{index}_type_invalid")
            if not target_id_text:
                errors.append(f"target_{index}_id_empty")
            else:
                if not target_id_text.isascii() or not target_id_text.isdigit() or int(target_id_text) <= 0:
                    errors.append(f"target_{index}_id_not_numeric")
    return errors


def persist_internal_attachment(cfg: Config, attachment: Any, request_id: str, index: int) -> tuple[PersistedMedia | None, dict[str, Any] | None]:
    if not isinstance(attachment, dict):
        return None, {"index": index, "error": "attachment_not_object"}

    required = {"type", "file_name", "mime_type", "base64"}
    missing = sorted(required - set(attachment.keys()))
    if missing:
        return None, {"index": index, "error": "missing_fields", "fields": missing}

    file_name = str(attachment.get("file_name") or "").strip()
    mime_type = str(attachment.get("mime_type") or "").strip().lower()
    raw_base64 = attachment.get("base64")
    if not file_name or not mime_type or not isinstance(raw_base64, str) or not raw_base64.strip():
        return None, {"index": index, "error": "invalid_attachment_fields"}

    data, uri_mime = decode_base64_media(raw_base64)
    if data is None:
        return None, {"index": index, "file_name": file_name, "error": "base64_decode_failed"}

    expected_size = safe_int(attachment.get("size_bytes"))
    if expected_size is not None and expected_size != len(data):
        return None, {
            "index": index,
            "file_name": file_name,
            "error": "size_mismatch",
            "expected": expected_size,
            "actual": len(data),
        }

    digest = hashlib.sha256(data).hexdigest()
    expected_sha = str(attachment.get("sha256") or "").strip().lower()
    if expected_sha and expected_sha != digest:
        return None, {"index": index, "file_name": file_name, "error": "sha256_mismatch"}

    kind = str(attachment.get("type") or "file").strip().lower() or "file"
    saved = save_media_bytes(
        cfg,
        data,
        file_name=file_name,
        mime_type=uri_mime or mime_type,
        request_id=request_id,
        namespace="ito",
        path_hint=str(index),
        kind=kind,
        caption=str(attachment.get("caption") or "").strip(),
    )
    return saved, None


def split_summary(summary: str, max_len: int, *, outbound_limit: int) -> list[str]:
    """Split a summary into QQ messages; placeholders never straddle two messages.

    Summaries without placeholders keep the original splitting exactly. With
    placeholders, whole lines are packed while the visible text stays within
    `max_len` and each message holds at most MAX_INLINE_IMAGES_PER_MESSAGE images.
    """
    if not INLINE_ATTACHMENT_RE.search(summary or ""):
        return split_text_for_qq(summary, max_len, outbound_limit=outbound_limit)
    text = truncate_text((summary or "").strip(), outbound_limit) or ""
    chunks: list[str] = []
    lines: list[str] = []
    size = images = 0

    def flush() -> None:
        nonlocal size, images
        chunk = "\n".join(lines).strip()
        if chunk:
            chunks.append(chunk)
        lines.clear()
        size = images = 0

    for line in text.split("\n"):
        line_images = len(INLINE_ATTACHMENT_RE.findall(line))
        if not line_images and len(line) > max_len:
            flush()
            parts = split_text_for_qq(line, max_len, outbound_limit=0)
            chunks.extend(parts[:-1])
            line = parts[-1]
        visible = len(INLINE_ATTACHMENT_RE.sub("", line))
        if lines and (size + 1 + visible > max_len or images + line_images > MAX_INLINE_IMAGES_PER_MESSAGE):
            flush()
        size += visible + (1 if lines else 0)
        images += line_images
        lines.append(line)
    flush()
    return chunks or ["(empty)"]


def prepare_inline_images(cfg: Config, payload: dict[str, Any], request_id: str) -> tuple[dict[int, str], dict[int, str], int]:
    """Decode the image attachments the summary places inline.

    Returns image URIs and fallback texts by attachment index, and the number of
    referenced attachments that could not be shown as images.
    """
    attachments = payload["attachments"]
    images: dict[int, str] = {}
    fallbacks: dict[int, str] = {}
    failures = 0
    for index in sorted({int(m.group(1)) for m in INLINE_ATTACHMENT_RE.finditer(payload["summary"])}):
        attachment = attachments[index] if index < len(attachments) else None
        caption = str(attachment.get("caption") or "").strip() if isinstance(attachment, dict) else ""
        fallbacks[index] = f"[{caption}]" if caption else "[图片]"
        try:
            saved, error = persist_internal_attachment(cfg, attachment, request_id, index)
        except Exception:
            saved, error = None, {"error": "attachment_preparation_failed"}
        uri = file_to_base64_uri(saved.internal_path) if saved is not None and not error and saved.is_image else None
        if uri is None:
            failures += 1
            continue
        images[index] = uri
    return images, fallbacks, failures


def chunk_segments(chunk: str, images: dict[int, str], fallbacks: dict[int, str]) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []

    def text(value: str) -> None:
        if not value:
            return
        if segments and segments[-1]["type"] == "text":
            segments[-1]["data"]["text"] += value
        else:
            segments.append({"type": "text", "data": {"text": value}})

    position = 0
    for match in INLINE_ATTACHMENT_RE.finditer(chunk):
        text(chunk[position:match.start()])
        index = int(match.group(1))
        if index in images:
            segments.append(image_segment(images[index]))
        else:
            text(fallbacks.get(index, "[图片]"))
        position = match.end()
    text(chunk[position:])
    return segments or [{"type": "text", "data": {"text": "(empty)"}}]


def handle_internal_notification(
    cfg: Config,
    payload: dict[str, Any],
    *,
    request_id: str,
    request_meta: dict[str, Any],
    auth: dict[str, Any],
) -> HandlerResult:
    errors = validate_internal_payload(payload)
    if errors:
        record = {
            "ts": now_iso(),
            "request_id": request_id,
            "layer": "message",
            "route": "ito",
            "outcome": "rejected",
            "errors": errors,
            "request": request_meta,
            "auth": auth,
            "payload": sanitize_for_log(payload),
        }
        append_message_log(cfg, record)
        append_error_log(cfg, {**record, "layer": "error", "stage": "validation", "error_type": "internal_notification_invalid"})
        return HandlerResult(400, {"ok": False, "route": "ito", "error": "invalid internal notification", "errors": errors, "request_id": request_id})

    store = DeliveryStore(cfg.media_dir)
    try:
        with store.claim(payload) as prior:
            if prior is not None:
                return HandlerResult(200, {**prior, "duplicate": True})
            return _forward_durable(cfg, payload, store, request_id)
    except DeliveryBusy:
        return HandlerResult(503, {"ok": False, "state": "in_progress", "request_id": request_id})
    except DeliveryConflict:
        return HandlerResult(409, {"ok": False, "state": "identity_conflict", "request_id": request_id})
    finally:
        store.close()


def _forward_durable(cfg, payload, store, request_id):
    key = payload["notification_id"]
    targets, _ = parse_internal_targets(payload["targets"])
    # A transport timeout may mean QQ already accepted the message. Do not
    # blindly replay an uncertain downstream side effect inside post_json.
    outbound = replace(cfg, retries=0)
    chunks = store.text_plan(key, split_summary(payload["summary"], cfg.chunk_size,
                                                outbound_limit=cfg.outbound_text_max_chars))
    counts = {"confirmed": 0, "failed": 0, "uncertain": 0}
    muted = 0
    # Inline images are part of the text messages, so they are prepared first.
    inline_images, fallbacks, attachment_failures = prepare_inline_images(cfg, payload, request_id)

    def deliver(step, send):
        state = store.state(key, step)
        if state == "confirmed":
            return state
        if state == "uncertain":
            return state
        store.set_state(key, step, "sending")
        try:
            report = send()
            state = ("confirmed" if report.results and all(r.get("ok") is True for r in report.results)
                     else "uncertain" if not report.results or any(r.get("error") for r in report.results)
                     else "failed")
        except Exception:
            state = "uncertain"
        store.set_state(key, step, state)
        return state

    for target in targets:
        for index, chunk in enumerate(chunks):
            step = f"text:{target.kind}:{target.id}:{index}"
            if cfg.mutes(target.kind, target.id):
                # Muted by configuration: nothing is sent, and the step counts as
                # done so producers do not retry. The request log still has it.
                if store.state(key, step) == "pending":
                    store.set_state(key, step, "muted")
                counts["confirmed"] += 1
                muted += 1
                continue
            if INLINE_ATTACHMENT_RE.search(chunk):
                segments = chunk_segments(chunk, inline_images, fallbacks)
                state = deliver(step, lambda: send_segments(outbound, segments, [target]))
            else:
                state = deliver(step, lambda: send_text(outbound, chunk, [target]))
            counts[state] += 1
            if state != "confirmed":
                # Preserve order within a target; other targets still proceed.
                break

    # Text is always attempted before standalone attachment decoding or sending;
    # attachments placed inline were already delivered with the text.
    if targets and counts["failed"] == 0 and counts["uncertain"] == 0:
        for index, attachment in enumerate(payload["attachments"]):
            if index in fallbacks:
                continue
            try:
                saved, error = persist_internal_attachment(cfg, attachment, request_id, index)
            except Exception:
                saved, error = None, {"error": "attachment_preparation_failed"}
            if error or saved is None:
                attachment_failures += 1
                continue
            for target in targets:
                if cfg.mutes(target.kind, target.id):
                    continue
                step = f"attachment:{target.kind}:{target.id}:{index}"
                if saved.is_image:
                    uri = file_to_base64_uri(saved.internal_path)
                    if uri is None:
                        attachment_failures += 1
                        continue
                    send = lambda: send_segments(outbound, [image_segment(uri)], [target])
                else:
                    send = lambda: send_file(outbound, saved.public_path, saved.file_name, [target])
                if deliver(step, send) != "confirmed":
                    attachment_failures += 1

    state = ("accepted_no_targets" if not targets else
             "uncertain" if counts["uncertain"] else
             "partial" if counts["failed"] and counts["confirmed"] else
             "failed" if counts["failed"] else "forwarded")
    status = 409 if state == "uncertain" else 502 if counts["failed"] else 200
    body = {"ok": state == "forwarded", "state": state, "route": "ito",
            "request_id": request_id, "targets": len(targets),
            "deliveries": counts["confirmed"] - muted, "text_confirmed": counts["confirmed"],
            "text_failed": counts["failed"], "text_uncertain": counts["uncertain"],
            "text_muted": muted,
            "attachments": len(payload["attachments"]),
            "attachment_failures": attachment_failures}
    if state in {"forwarded", "accepted_no_targets"}:
        store.finish(key, body)
    record = {"ts": now_iso(), "notification_id": key, **body}
    append_message_log(cfg, record)
    if status != 200 or attachment_failures:
        append_error_log(cfg, {**record, "error_type": "attachment_forward_failed" if attachment_failures else "forward_failed"})
    return HandlerResult(status, body)
