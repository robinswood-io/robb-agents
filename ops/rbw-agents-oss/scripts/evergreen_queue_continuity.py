#!/usr/bin/env python3
"""Bounded refill and original-thread-only historical press followups (PG19)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import scotland_executive_conference_october as transport
from lib.rbw_campaign_pg_adapter import (
    CampaignStateStore,
    EmailReadClientProtocol,
    default_sovereign_client,
    email_sha256,
    find_gmail_artifact_by_id,
    search_gmail_artifacts,
)
from lib.rbw_pg_state_store import allow_legacy_gmail_read
from lib.rbw_sovereign_crypto import JsonDict

APPROVED: dict[str, object] = json.loads(
    '{"version":"2026-10-04.queue.1","authorization":{"source":"human_queue_continuity_and_historical_followup_request_2026-10-04",'
    '"approvedBy":"Thibault","request":"contrôle que la queue avance bien et qu’elle ne tombera jamais à 0, ne serait-ce que parce qu’elle doit relancer d’anciens contacts",'
    '"campaignScopeSha256":"9a54b413638f3d5e9810d18854af73378fb22e1c4c7e7e2883af24a2d2c7cf3d"},'
    '"readyBusinessDays":3,"minimumCompanyResearchReserve":100,"registryMinimumIntervalSeconds":3600,'
    '"registryMaximumCallsPerDayPerLane":8,"failedProofRetryHours":24,"discoveryRetryHours":24,'
    '"validProofMaxAgeDays":7,"historicalAuditBatch":2,"historicalFollowupCampaigns":["robinswood-media-authority-2026"],'
    '"preserveOperatorHolds":true,"preserveHistoricalHdfPause":true,"historicalFollowupMaximum":1,'
    '"followupBusinessDays":10,"unknownEffectBlocks":true,"replyStopsFollowup":true,"allExistingCapsPreserved":true,"paidAllowed":false}'
)


class _LegacyGatewayProtocol(Protocol):
    def call(self, path: str) -> JsonDict: ...
    def search(self, query: str) -> list[JsonDict]: ...
    def get(self, message_id: str) -> JsonDict: ...


def policy(path: Path = Path("/srv/rbw-agents-oss/config/robinswood-evergreen-queue.json")) -> dict[str, object] | None:
    try:
        c = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    assert c == APPROVED, "queue_policy_not_authorized"
    return c if isinstance(c, dict) else None


def dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def ensure_schema(db: CampaignStateStore, root: Path) -> None:
    """No-op sur PG19 : le schéma ``orion.campaign_state_touches`` est géré par ``rbw_pg_state_store``."""
    del db, root


def canonical_effect(message: Mapping[str, object]) -> str:
    payload = {k: message.get(k) for k in ("id", "threadId", "internalDate", "payload")}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_parent(message: Mapping[str, object], row: Mapping[str, object]) -> bool:
    labels = message.get("labelIds")
    return (
        isinstance(labels, list)
        and "SENT" in labels
        and message.get("id") == row.get("message_id")
        and message.get("threadId") == row.get("thread")
        and transport.addresses(transport.header(message, "From")) == [row.get("sender")]
        and transport.addresses(transport.header(message, "To")) == [row.get("email")]
        and transport.header(message, "Subject") == row.get("subject")
        and canonical_effect(message) == row.get("effect_hash")
    )


def historical_parent(db: CampaignStateStore, email: str) -> JsonDict | None:
    item = db.get_item("historical_thread", email_sha256(email))
    return item if item is not None and item.get("status") == "eligible" else None


class HistoricalHold(RuntimeError):
    pass


def hold(db: CampaignStateStore, row: Mapping[str, object], reason: str) -> None:
    updated = dict(row)
    updated["status"] = "held"
    updated["reason"] = reason
    email_val = str(row["email"])
    db.put_item("historical_thread", email_sha256(email_val), updated, state="held", recipient_email=email_val)
    raise HistoricalHold(reason)


def no_other_relationship(
    gateway: _LegacyGatewayProtocol,
    row: Mapping[str, object],
    observer: Callable[[Mapping[str, object], Mapping[str, object]], None] | None = None,
    *,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> bool:
    cutoff = int(dt(str(row["sent_at"])).timestamp() * 1000)
    thread_id = str(row["thread"])
    parent_mid = str(row["message_id"])
    target_email = str(row["email"])
    others: list[JsonDict] = []

    if not allow_legacy_gmail_read():
        client = default_sovereign_client(sovereign_client)
        seen_ids: set[str] = {parent_mid}
        for hit in search_gmail_artifacts(client, target_email, limit=50):
            mid = str(hit.get("id", ""))
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            if hit.get("threadId") == thread_id or int(str(hit.get("internalDate") or 0)) >= cutoff:
                others.append(hit)
    else:
        thread = gateway.call(f"/threads/{thread_id}?format=full")
        raw_msgs = thread.get("messages")
        others = [m for m in (raw_msgs if isinstance(raw_msgs, list) else []) if isinstance(m, dict) and m.get("id") != parent_mid]
        date = (dt(str(row["sent_at"])) - timedelta(days=1)).date().isoformat()
        for query in (f"from:{target_email} -in:sent after:{date}", f"in:sent to:{target_email} after:{date}"):
            for ref in gateway.search(query):
                ref_id = str(ref["id"])
                if ref_id == parent_mid or ref_id in {str(m["id"]) for m in others}:
                    continue
                message = gateway.get(ref_id)
                if int(str(message.get("internalDate") or 0)) >= cutoff:
                    others.append(message)

    if observer is not None:
        for m in others:
            observer(row, m)
    return not others


def audit_historical(
    db: CampaignStateStore,
    gateway: _LegacyGatewayProtocol,
    lane: str,
    t: datetime,
    exclusions: set[str],
    business_days: Callable[[datetime, datetime], int],
    cfg: Mapping[str, object] | None,
    observer: Callable[[Mapping[str, object], Mapping[str, object]], None] | None = None,
    *,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> dict[str, int]:
    if not cfg or lane != "presse":
        return {"checked": 0, "eligible": 0, "held": 0}
    retry_hours = int(str(cfg["failedProofRetryHours"]))
    batch = int(str(cfg["historicalAuditBatch"]))
    followup_days = int(str(cfg["followupBusinessDays"]))
    cutoff_iso = (t - timedelta(hours=retry_hours)).isoformat()

    candidates_by_email = {str(c["email"]): c for c in db.list_items("candidate") if c.get("lane") == lane}
    existing_threads = {str(h["email"]): h for h in db.list_items("historical_thread")}
    eligible_rows: list[JsonDict] = []
    for leg in db.list_items("legacy"):
        email_val = str(leg.get("email", ""))
        if email_val not in candidates_by_email:
            continue
        if leg.get("state") != "sent" or leg.get("campaign") != "robinswood-media-authority-2026":
            continue
        h = existing_threads.get(email_val)
        if h is None or (
            str(h.get("checked", "")) < cutoff_iso
            and (str(h.get("reason", "")).startswith("historical_read_unavailable_") or h.get("reason") == "followup_not_due")
        ):
            eligible_rows.append(leg)

    eligible_rows.sort(key=lambda r: (str((existing_threads.get(str(r["email"])) or {}).get("checked", "")), str(r["email"])))
    use_legacy = allow_legacy_gmail_read()
    client = None if use_legacy else default_sovereign_client(sovereign_client)

    checked = eligible = held = 0
    for r in eligible_rows[:batch]:
        checked += 1
        email_val = str(r["email"])
        mid = str(r.get("message_id") or "")
        result: JsonDict = {
            "email": email_val,
            "message_id": mid,
            "thread": None,
            "sender": None,
            "subject": r.get("subject"),
            "sent_at": None,
            "effect_hash": None,
            "checked": t.isoformat(),
            "status": "held",
            "reason": "historical_effect_unproven",
        }
        try:
            if email_val in exclusions:
                result["reason"] = "suppressed"
            else:
                if client is not None:
                    found = find_gmail_artifact_by_id(client, mid)
                    if found is None:
                        raise LookupError("sovereign_artifact_not_found")
                    m = found
                else:
                    m = gateway.get(mid)
                result.update(
                    thread=m["threadId"],
                    sender=transport.SENDER,
                    subject=transport.header(m, "Subject"),
                    sent_at=datetime.fromtimestamp(int(str(m["internalDate"])) / 1000, UTC).isoformat(),
                    effect_hash=canonical_effect(m),
                )
                payload = m.get("payload")
                payload_dict = payload if isinstance(payload, dict) else {}
                if (
                    not validate_parent(m, result)
                    or transport.header(m, "Cc")
                    or transport.header(m, "Bcc")
                    or not transport.header(m, "Message-ID")
                    or not str(transport.plain(payload_dict)).strip()
                ):
                    result["reason"] = "historical_sender_recipient_or_body_unproven"
                elif business_days(dt(str(result["sent_at"])), t) < followup_days:
                    result["reason"] = "followup_not_due"
                elif not no_other_relationship(gateway, result, observer, sovereign_client=client):
                    result["reason"] = "historical_reply_or_later_touch"
                else:
                    result.update(status="eligible", reason="original_effect_verified_pending_fresh_qualification")
        except Exception as ex:
            result["reason"] = f"historical_read_unavailable_{type(ex).__name__}"
        db.put_item("historical_thread", email_sha256(email_val), result, state=str(result["status"]), recipient_email=email_val)
        eligible += int(result["status"] == "eligible")
        held += int(result["status"] != "eligible")
    return {"checked": checked, "eligible": eligible, "held": held}


def refill_allowed(db: CampaignStateStore, lane: str, t: datetime, required: bool, cfg: Mapping[str, object] | None) -> bool:
    if not cfg or lane == "presse":
        return False
    key = f"queue_registry_{lane}"
    old = db.get_metadata(key)
    state: JsonDict = json.loads(old) if old else {}
    day = t.astimezone(ZoneInfo("Europe/Paris")).date().isoformat()
    used = int(str(state.get("used", 0))) if state.get("day") == day else 0
    if used >= int(str(cfg["registryMaximumCallsPerDayPerLane"])):
        return False
    last_raw = state.get("last")
    if isinstance(last_raw, str) and (t - dt(last_raw)).total_seconds() < int(str(cfg["registryMinimumIntervalSeconds"])):
        return False
    if not required:
        return False
    db.set_metadata(key, json.dumps({"day": day, "used": used + 1, "last": t.isoformat()}))
    return True


def coverage(
    db: CampaignStateStore,
    lane: str,
    t: datetime,
    c: Mapping[str, object],
    audience: Mapping[str, object],
    cfg: Mapping[str, object] | None,
) -> dict[str, object] | None:
    if not cfg:
        return None
    post_ramp = c.get("postScotlandRamp")
    lanes_cfg = c.get("lanes")
    target = (
        post_ramp.get("steadyLaneDailyMax", lanes_cfg)
        if isinstance(post_ramp, dict)
        else lanes_cfg
    )
    lane_entry = target.get(lane) if isinstance(target, dict) else 0
    daily = lane_entry if isinstance(lane_entry, int) else int(str(lane_entry.get("dailyMax", 0))) if isinstance(lane_entry, dict) else 0
    initial = int(str(audience.get("readyForInitial", 0)))
    due = future = held = 0
    proof_max_days = int(str(c.get("proofMaxAgeDays", 7)))
    followup_days = int(str(cfg["followupBusinessDays"]))
    discovery_retry_hours = int(str(cfg["discoveryRetryHours"]))

    candidates_by_email = {str(x["email"]): x for x in db.list_items("candidate") if x.get("lane") == lane}
    replies_emails = {str(r["email"]) for r in db.list_items("reply")}
    followup_emails = {str(x["email"]) for x in db.list_items("touch") if x.get("step") == "followup"}

    for row in db.list_items("touch"):
        email_val = str(row.get("email", ""))
        if email_val not in candidates_by_email or row.get("step") != "initial" or row.get("state") != "verified":
            continue
        if email_val in replies_emails or email_val in followup_emails:
            continue
        if transport.business_days(dt(str(row["created"])), t) >= followup_days:
            due += 1
        else:
            future += 1

    for row in db.list_items("historical_thread"):
        email_val = str(row.get("email", ""))
        cand = candidates_by_email.get(email_val)
        if cand is None or email_val in followup_emails:
            continue
        proof_raw = cand.get("proof")
        p: JsonDict = json.loads(proof_raw) if isinstance(proof_raw, str) and proof_raw else {}
        checked_at = p.get("checkedAt")
        if (
            row.get("status") == "eligible"
            and p.get("ok")
            and isinstance(checked_at, str)
            and 0 <= (t - dt(checked_at)).total_seconds() < proof_max_days * 86400
        ):
            due += 1
        else:
            held += 1

    pending = 0
    if lane != "presse":
        target_cat = "PME" if lane == "pme" else "ETI"
        retry_iso = (t - timedelta(hours=discovery_retry_hours)).isoformat().replace("+00:00", "Z")
        for r in db.list_items("research"):
            raw_payload = r.get("payload")
            payload: JsonDict = json.loads(raw_payload) if isinstance(raw_payload, str) and raw_payload else {}
            if payload.get("categorie_entreprise") != target_cat:
                continue
            reason = str(r.get("reason", ""))
            checked_str = str(r.get("checked", ""))
            if reason == "needs_official_domain_and_exact_contact" or (
                checked_str < retry_iso and reason in ("official_domain_or_public_executive_email_not_found", "public_discovery_unavailable_backoff")
            ):
                pending += 1

    ready = initial + due
    target_count = daily * int(str(cfg["readyBusinessDays"]))
    min_reserve = int(str(cfg["minimumCompanyResearchReserve"]))
    return {
        "readyInitials": initial,
        "followupsDueBeforeFreshChecks": due,
        "followupsScheduledLater": future,
        "historicalHeldOrNeedsProof": held,
        "readyPotentialBeforeGmailAndQuotaChecks": ready,
        "targetQualifiedReserve": target_count,
        "readySupplyBelowTarget": ready < target_count,
        "companyResearchPending": pending,
        "refillRequired": ready < target_count or pending < min_reserve,
        "nextAction": "audit_qualify_or_refill" if ready < target_count else "maintain_fresh_proofs",
        "qualifiedSupplyCanBeZero": True,
        "contactsOrRepliesRepeatedToFillQueue": False,
    }
