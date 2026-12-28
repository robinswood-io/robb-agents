#!/usr/bin/env python3
"""Shared, fail-closed Gmail pacing and effect journal for Robinswood campaigns (PG19)."""

from __future__ import annotations

import base64
import fcntl
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from lib.rbw_campaign_pg_adapter import (
    EmailReadClientProtocol,
    default_sovereign_client,
    list_gmail_artifacts_since,
    search_gmail_artifacts,
)
from lib.rbw_pg_state_store import (
    PgStateStoreError,
    PgStateStoreProtocol,
    allow_legacy_gmail_read,
    open_state_store,
)
from lib.rbw_sovereign_crypto import JsonDict

OPS = Path("/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops")
SENDER = "thibault@robinswood.io"
ROBB = "robb@robinswood.io"
SENDER_STRATEGY = "2026-10-04.1"
PROSPECTING = {"robinswood-evergreen-france-pme", "robinswood-evergreen-france-eti"}
LIMITS = {"daily": 40, "weekly": 200, "hourly": 6, "intervalSeconds": 600}
ALLOWED = {
    "scotland-executive-conference-october-2026",
    "robinswood-evergreen-france-presse",
    "robinswood-evergreen-france-pme",
    "robinswood-evergreen-france-eti",
}


class _GatewayProtocol(Protocol):
    def call(self, path: str) -> JsonDict: ...
    def search(self, query: str) -> list[JsonDict]: ...
    def get(self, message_id: str) -> JsonDict: ...


class SenderGuardBlocked(RuntimeError):
    def __init__(self, message: str, write_attempted: bool = False) -> None:
        super().__init__(message)
        self.write_attempted = write_attempted


def utcnow() -> datetime:
    return datetime.now(UTC)


def database(path: Path | str | None = None, *, store: PgStateStoreProtocol | None = None) -> PgStateStoreProtocol:
    """Retourne le store souverain PG19 (``path`` ignoré hors compatibilité de signature)."""
    del path
    if store is not None:
        return store
    try:
        return open_state_store(allow_memory_mode=True)
    except PgStateStoreError as exc:
        raise SenderGuardBlocked(f"sender_guard_database_unavailable:{exc}") from exc


def values(msg: EmailMessage, name: str) -> list[str]:
    return [a.lower() for _, a in getaddresses([str(msg.get(name, ""))])]


def parse_raw(raw: str) -> EmailMessage:
    parsed = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw + "=" * ((-len(raw)) % 4)))
    if not isinstance(parsed, EmailMessage):
        raise SenderGuardBlocked("invalid_email_message")
    return parsed


def expected(raw: str) -> tuple[EmailMessage, str, str]:
    m = parse_raw(raw)
    op = str(m.get("X-RBW-Operation", ""))
    cid = str(m.get("X-RBW-Campaign", ""))
    if cid not in ALLOWED or not op or str(m.get("Message-ID", "")) != f"<{op}@robinswood.io>":
        raise SenderGuardBlocked("unapproved_campaign_or_operation")
    sender = values(m, "From")
    if sender not in [[SENDER], [ROBB]] or len(values(m, "To")) != 1 or m.get("Cc") or m.get("Bcc"):
        raise SenderGuardBlocked("invalid_sender_or_recipients")
    if sender == [ROBB]:
        if cid not in PROSPECTING or str(m.get("X-RBW-Sender-Strategy", "")) != SENDER_STRATEGY:
            raise SenderGuardBlocked("unapproved_robb_campaign_or_strategy")
        body = m.get_body(preferencelist=("plain",))
        if values(m, "Reply-To") != [ROBB] or not body or "Je suis Robb, l’assistant IA de Robinswood." not in body.get_content():
            raise SenderGuardBlocked("robb_disclosure_or_reply_identity_missing")
    if any(p.get_content_disposition() == "attachment" for p in m.walk()):
        raise SenderGuardBlocked("attachments_forbidden")
    return m, op, cid


def plain(payload: Mapping[str, object]) -> str:
    if payload.get("mimeType") == "text/plain":
        body_obj = payload.get("body")
        data = str(body_obj.get("data", "")) if isinstance(body_obj, Mapping) else ""
        return base64.urlsafe_b64decode(data + "=" * ((-len(data)) % 4)).decode()
    parts = payload.get("parts")
    if not isinstance(parts, list):
        return ""
    return "".join(plain(p) for p in parts if isinstance(p, Mapping))


def header(msg: Mapping[str, object], name: str) -> str:
    payload = msg.get("payload")
    headers = payload.get("headers") if isinstance(payload, Mapping) else None
    if not isinstance(headers, list):
        return ""
    for item in headers:
        if isinstance(item, Mapping) and str(item.get("name", "")).lower() == name.lower():
            return str(item.get("value", ""))
    return ""


def _has_attachment(part: Mapping[str, object]) -> bool:
    if bool(part.get("filename")):
        return True
    parts = part.get("parts")
    if not isinstance(parts, list):
        return False
    return any(_has_attachment(x) for x in parts if isinstance(x, Mapping))


def verify(msg: Mapping[str, object], raw: str, thread: str | None = None) -> tuple[bool, dict[str, bool]]:
    m, op, cid = expected(raw)

    def addr(n: str) -> list[str]:
        return [a.lower() for _, a in getaddresses([header(msg, n)])]

    body = m.get_body(preferencelist=("plain",))
    content = body.get_content().replace("\r\n", "\n") if body is not None else ""
    payload = msg.get("payload")
    payload_map: Mapping[str, object] = payload if isinstance(payload, Mapping) else {}
    label_ids = msg.get("labelIds")
    labels = label_ids if isinstance(label_ids, list) else []
    checks: dict[str, bool] = {
        "sent": "SENT" in labels,
        "sender": addr("From") == values(m, "From"),
        "recipient": addr("To") == values(m, "To"),
        "noCcBcc": not header(msg, "Cc") and not header(msg, "Bcc"),
        "subject": header(msg, "Subject") == str(m["Subject"]),
        "bodySignature": plain(payload_map).replace("\r\n", "\n") == content,
        "operation": header(msg, "X-RBW-Operation") == op,
        "campaign": header(msg, "X-RBW-Campaign") == cid,
        "messageId": header(msg, "Message-ID") == str(m["Message-ID"]),
        "noAttachments": not _has_attachment(payload_map),
        "thread": not thread or msg.get("threadId") == thread,
        "replyIdentity": not m.get("Reply-To") or addr("Reply-To") == values(m, "Reply-To"),
        "senderStrategy": not m.get("X-RBW-Sender-Strategy") or header(msg, "X-RBW-Sender-Strategy") == str(m["X-RBW-Sender-Strategy"]),
    }
    return all(checks.values()), checks


def sent_messages(
    gateway: _GatewayProtocol,
    t: datetime,
    metadata_cache: PgStateStoreProtocol | None = None,
    *,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> list[JsonDict]:
    monday = t.astimezone(ZoneInfo("Europe/Paris")).replace(hour=0, minute=0, second=0, microsecond=0)
    monday -= timedelta(days=monday.weekday())
    since_dt = monday - timedelta(seconds=3600)

    if not allow_legacy_gmail_read():
        client = default_sovereign_client(sovereign_client)
        artifacts = list_gmail_artifacts_since(client, since_iso=since_dt.astimezone(UTC).isoformat(), limit=500)
        return [m for m in artifacts if "SENT" in (m.get("labelIds") if isinstance(m.get("labelIds"), list) else [])]

    q = f"in:sent after:{int(since_dt.timestamp())}"
    result: list[JsonDict] = []
    token: str | None = None
    for _ in range(6):
        params: dict[str, object] = {"q": q, "maxResults": 100}
        if token:
            params["pageToken"] = token
        page = gateway.call("/messages?" + urlencode(params))
        raw_messages = page.get("messages")
        items = raw_messages if isinstance(raw_messages, list) else []
        for x in items:
            if not isinstance(x, Mapping):
                continue
            mid = str(x.get("id", ""))
            cached = metadata_cache.get_sender_metadata(mid) if metadata_cache is not None else None
            if cached is not None:
                m = cached
            else:
                m = gateway.call(f"/messages/{mid}?format=metadata&metadataHeaders=From&fields=id,internalDate,labelIds,payload(headers)")
                if metadata_cache is not None:
                    metadata_cache.put_sender_metadata(mid, m)
            labels = m.get("labelIds")
            if isinstance(labels, list) and "SENT" in labels:
                result.append(m)
        next_token = page.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            return result
        token = next_token
    raise SenderGuardBlocked("sender_history_overflow")


def counts(messages: list[JsonDict], t: datetime) -> dict[str, int | float | None]:
    local = t.astimezone(ZoneInfo("Europe/Paris"))
    day = local.date()
    monday = day - timedelta(days=day.weekday())
    times: list[datetime] = []
    for m in messages:
        raw_ms = m.get("internalDate")
        if isinstance(raw_ms, (int, float, str)):
            times.append(datetime.fromtimestamp(int(raw_ms) / 1000, UTC))
    return {
        "daily": sum(x.astimezone(ZoneInfo("Europe/Paris")).date() == day for x in times),
        "weekly": sum(x.astimezone(ZoneInfo("Europe/Paris")).date() >= monday for x in times),
        "hourly": sum(x > t - timedelta(hours=1) for x in times),
        "lastSeconds": (t - max(times)).total_seconds() if times else None,
    }


def capacity(messages: list[JsonDict], t: datetime) -> dict[str, int | float | None]:
    c = counts(messages, t)
    for k in ("daily", "weekly", "hourly"):
        val = c[k]
        if isinstance(val, (int, float)) and val >= LIMITS[k]:
            raise SenderGuardBlocked(f"shared_sender_{k}_cap")
    last_seconds = c["lastSeconds"]
    if isinstance(last_seconds, (int, float)) and last_seconds < LIMITS["intervalSeconds"]:
        raise SenderGuardBlocked("shared_sender_interval")
    return c


def reconcile(
    db: PgStateStoreProtocol,
    gateway: _GatewayProtocol,
    *,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> None:
    use_legacy = allow_legacy_gmail_read()
    client = None if use_legacy else default_sovereign_client(sovereign_client)
    for r in db.list_unverified_guard_effects():
        raw_val = str(r["raw"])
        thread_val = str(r["thread"]) if r.get("thread") is not None else None
        _, op, _ = expected(raw_val)
        if client is not None:
            hits = search_gmail_artifacts(client, f"rfc822msgid:{op}@robinswood.io", limit=10)
            matches = [h for h in hits if header(h, "X-RBW-Operation") == op or header(h, "Message-ID") == f"<{op}@robinswood.io>"]
            if len(matches) != 1:
                raise SenderGuardBlocked(f"unresolved_gmail_effect:{op}")
            m = matches[0]
        else:
            found = gateway.search(f"in:sent rfc822msgid:{op}@robinswood.io")
            if len(found) != 1:
                raise SenderGuardBlocked(f"unresolved_gmail_effect:{op}")
            m = gateway.get(str(found[0]["id"]))
        ok, checks = verify(m, raw_val, thread_val)
        if not ok:
            raise SenderGuardBlocked(f"unverified_gmail_effect:{op}")
        db.update_guard_effect(op, state="verified", gmail_id=str(m["id"]), checks=checks)


def shared_send(
    gateway: _GatewayProtocol,
    raw: str,
    thread_id: str | None,
    send_once: Callable[[], JsonDict],
    ops: Path = OPS,
    t: datetime | None = None,
    *,
    store: PgStateStoreProtocol | None = None,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> JsonDict:
    """No write retry. Global lock covers reads, durable PG19 reservation and effect."""
    ops.mkdir(parents=True, exist_ok=True)
    _, op, cid = expected(raw)
    owns_store = store is None
    with (ops / "outbound-sender-guard.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db = database(ops / "outbound-sender-guard.sqlite3", store=store)
        try:
            try:
                reconcile(db, gateway, sovereign_client=sovereign_client)
            except SenderGuardBlocked:
                raise
            except Exception as exc:
                raise SenderGuardBlocked(f"shared_sender_preflight_read_failed:{type(exc).__name__}") from exc
            prior = db.get_guard_effect(op)
            if prior is not None:
                if str(prior["raw"]) != raw or (prior.get("thread") or None) != (thread_id or None):
                    raise SenderGuardBlocked("operation_payload_changed")
                prior_gmail_id = str(prior["gmail_id"])
                resolved_thread = thread_id
                if allow_legacy_gmail_read():
                    resolved_thread = str(gateway.get(prior_gmail_id)["threadId"])
                elif sovereign_client is not None:
                    hits = search_gmail_artifacts(sovereign_client, prior_gmail_id, limit=5)
                    matched = next((h for h in hits if h.get("id") == prior_gmail_id), None)
                    if matched is not None:
                        resolved_thread = str(matched.get("threadId") or thread_id or "")
                return {"id": prior_gmail_id, "threadId": resolved_thread, "deduplicated": True}
            moment = t or utcnow()
            local = moment.astimezone(ZoneInfo("Europe/London" if cid.startswith("scotland-") else "Europe/Paris"))
            clock = local.strftime("%H:%M")
            if local.weekday() >= 5 or not ("09:00" <= clock < "12:00" or "14:00" <= clock < "18:00"):
                raise SenderGuardBlocked("shared_sender_window_closed")
            try:
                capacity(sent_messages(gateway, moment, metadata_cache=db, sovereign_client=sovereign_client), moment)
            except SenderGuardBlocked:
                raise
            except Exception as exc:
                raise SenderGuardBlocked(f"shared_sender_preflight_read_failed:{type(exc).__name__}") from exc
            db.insert_guard_effect(operation=op, campaign=cid, created_at=moment.isoformat(), state="reserved", raw=raw, thread=thread_id)
            result = send_once()
            sent_id = str(result["id"])
            db.update_guard_effect(op, state="acknowledged", gmail_id=sent_id)
            actual = gateway.get(sent_id)
            ok, checks = verify(actual, raw, thread_id)
            if not ok:
                raise SenderGuardBlocked(f"post_send_verification_failed:{op}", write_attempted=True)
            db.update_guard_effect(op, state="verified", checks=checks)
            return result
        finally:
            if owns_store:
                db.close()
