#!/usr/bin/env python3
"""Approved two-sender experiment; company ownership never changes on a retry (PG19)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import outbound_sender_guard as guard
from lib.rbw_campaign_pg_adapter import CampaignStateStore

PRIMARY = guard.SENDER
ROBB = guard.ROBB
VERSION = guard.SENDER_STRATEGY
DISCLOSURE = "Je suis Robb, l’assistant IA de Robinswood."
APPROVED: dict[str, object] = json.loads(
    '{"version":"2026-10-04.1","authorizationSource":"human_robb_sender_pilot_approval_2026-10-04",'
    '"approvedBy":"Thibault","approvedAt":"2026-10-04",'
    '"previousScopeSha256":"263e3bc6879eb1936762e96b06eff31329815995b82691326e36fc9b22624270",'
    '"primaryAccount":"thibault@robinswood.io","pressSender":"thibault@robinswood.io",'
    '"prospectingSenders":["thibault@robinswood.io","robb@robinswood.io"],'
    '"initialLaneDailyMax":{"pme":5,"eti":3},"steadyLaneDailyMax":{"pme":6,"eti":4},'
    '"initialProspectingDailyMaxPerSender":8,"steadyProspectingDailyMaxPerSender":10,'
    '"assignment":"balanced_immutable_company_with_hashed_ties",'
    '"existingConversations":"preserve_actual_sender_subject_thread","allEffectsConsumeQuota":true,'
    '"robbDisclosure":"Je suis Robb, l’assistant IA de Robinswood.",'
    '"learning":"isolate_sender_strategy_and_copy_version","sharedAccountCapsPreserved":true}'
)


def verify_contract(c: Mapping[str, object], digest: Callable[[object], str]) -> None:
    pilot = c.get("senderPilot")
    if not pilot:
        return
    assert pilot == APPROVED, "sender_pilot_scope_not_authorized"
    previous = {k: v for k, v in c.items() if k not in ("authorization", "senderPilot")}
    assert isinstance(pilot, dict)
    assert digest(previous) == pilot["previousScopeSha256"], "sender_pilot_prior_scope_changed"
    auth = c.get("authorization")
    assert isinstance(auth, dict) and auth.get("latestApprovalSource") == pilot["authorizationSource"], "sender_pilot_approval_missing"
    assert c.get("sharedSender") == {"dailyMax": 40, "weeklyMax": 200, "hourlyMax": 6, "minimumIntervalSeconds": 600}, "shared_account_caps_changed"


def ensure_schema(db: CampaignStateStore, root: Path) -> None:
    """No-op sur PG19 : le schéma ``orion.campaign_state_touches`` est géré par ``rbw_pg_state_store``."""
    del db, root


def touch_identity(row: Mapping[str, object]) -> tuple[str, str]:
    m = guard.parse_raw(str(row["raw"]))
    senders = guard.values(m, "From")
    if len(senders) != 1 or senders[0] not in (PRIMARY, ROBB):
        raise RuntimeError("stored_sender_unproven")
    version = str(m.get("X-RBW-Sender-Strategy") or "legacy")
    if senders[0] == ROBB and version != VERSION:
        raise RuntimeError("stored_robb_strategy_unproven")
    if version not in ("legacy", VERSION):
        raise RuntimeError("stored_sender_strategy_unproven")
    return senders[0], version


def daily_usage(db: CampaignStateStore, t: datetime) -> dict[str, dict[str, int]]:
    day = t.astimezone(ZoneInfo("Europe/Paris")).date()
    counts: dict[str, dict[str, int]] = {s: {"pme": 0, "eti": 0, "total": 0} for s in (PRIMARY, ROBB)}
    for r in db.list_items("touch"):
        lane = str(r.get("lane", ""))
        if lane not in ("pme", "eti"):
            continue
        created_str = str(r["created"]).replace("Z", "+00:00")
        if datetime.fromisoformat(created_str).astimezone(ZoneInfo("Europe/Paris")).date() != day:
            continue
        sender, _ = touch_identity(r)
        counts[sender][lane] += 1
        counts[sender]["total"] += 1
    return counts


def quota(
    db: CampaignStateStore,
    lane: str,
    sender: str,
    t: datetime,
    cap: object,
    c: Mapping[str, object],
) -> bool:
    if not c.get("senderPilot") or lane == "presse":
        return True
    if not isinstance(cap, dict):
        return False
    ramp = cap.get("portfolioRamp")
    phase = ramp.get("phase") if isinstance(ramp, dict) else None
    pilot = c["senderPilot"]
    assert isinstance(pilot, dict)
    if phase in ("initial_20", "steady_30"):
        prefix = "initial" if phase == "initial_20" else "steady"
        lane_map = pilot[f"{prefix}LaneDailyMax"]
        lane_max = int(str(lane_map[lane])) if isinstance(lane_map, dict) else 0
        total_max = int(str(pilot[f"{prefix}ProspectingDailyMaxPerSender"]))
    else:
        lane_max = max(1, (int(str(cap["dailyCap"])) + 1) // 2)
        total_max = 3
    usage = daily_usage(db, t)[sender]
    return usage[lane] < lane_max and usage["total"] < total_max


def plan(
    db: CampaignStateStore,
    row: Mapping[str, object],
    step: str,
    c: Mapping[str, object],
    t: datetime,
    cap: object,
) -> tuple[str | None, str | None]:
    if not c.get("senderPilot"):
        return PRIMARY, "legacy"
    email_val = str(row["email"])
    account_val = str(row["account"])
    lane_val = str(row["lane"])
    original = next(
        (x for x in db.list_items("touch") if x.get("email") == email_val and x.get("step") == "initial"),
        None,
    )
    binding = db.get_item("sender_binding", account_val)
    if original is not None:
        sender, version = touch_identity(original)
        if binding is not None and (binding.get("sender"), binding.get("strategy")) != (sender, version):
            raise RuntimeError("company_sender_binding_changed")
    elif step != "initial":
        import evergreen_queue_continuity as continuity

        historical = continuity.historical_parent(db, email_val) if continuity.policy() else None
        if historical is None or historical.get("sender") != PRIMARY:
            raise RuntimeError("original_conversation_unproven")
        sender, version = PRIMARY, "legacy"
        if binding is not None and (binding.get("sender"), binding.get("strategy")) != (sender, version):
            return None, None
    elif binding is not None:
        sender, version = str(binding["sender"]), str(binding["strategy"])
    elif lane_val == "presse":
        sender, version = PRIMARY, VERSION
    else:
        all_bindings = db.list_items("sender_binding")
        assigned = {
            s: sum(1 for b in all_bindings if b.get("sender") == s and b.get("lane") == lane_val)
            for s in (PRIMARY, ROBB)
        }
        tie = int(hashlib.sha256(f"{account_val}|{VERSION}".encode()).hexdigest(), 16) % 2
        choices = [PRIMARY, ROBB] if tie == 0 else [ROBB, PRIMARY]
        choices.sort(key=lambda s: assigned[s])
        available = [s for s in choices if quota(db, lane_val, s, t, cap, c)]
        if not available:
            return None, None
        sender, version = available[0], VERSION
    if lane_val == "presse" and sender != PRIMARY:
        raise RuntimeError("press_sender_must_be_primary")
    return (sender, version) if quota(db, lane_val, sender, t, cap, c) else (None, None)


def bind(db: CampaignStateStore, row: Mapping[str, object], sender: str, version: str, t: datetime) -> None:
    account_val = str(row["account"])
    existing = db.get_item("sender_binding", account_val)
    if existing is not None and (existing.get("sender"), existing.get("strategy")) != (sender, version):
        raise RuntimeError("immutable_company_sender_conflict")
    db.put_item_if_absent(
        "sender_binding",
        account_val,
        {"account": account_val, "sender": sender, "strategy": version, "lane": str(row["lane"]), "created": t.isoformat()},
        state=version,
    )
