#!/usr/bin/env python3
"""Read-only Gmail legacy reconciliation via sovereign Orion client; no external sends."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import scotland_executive_conference_october as transport
from lib.rbw_campaign_pg_adapter import (
    EmailReadClientProtocol,
    default_sovereign_client,
    find_gmail_artifact_by_id,
)
from lib.rbw_pg_state_store import allow_legacy_gmail_read

ROOT = Path("/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops")
OUT = ROOT / "product-campaigns/robinswood-evergreen-france/legacy-gmail-audit.json"


def run(
    limit: int = 15,
    *,
    sovereign_client: EmailReadClientProtocol | None = None,
) -> dict[str, object]:
    result: dict[str, object] = (
        transport.read(OUT)
        if OUT.exists()
        else {"checked": {}, "startedAt": datetime.now(UTC).isoformat(), "newExternalSends": 0}
    )
    checked_obj = result.get("checked")
    checked_map: dict[str, object] = checked_obj if isinstance(checked_obj, dict) else {}
    result["checked"] = checked_map

    rows: list[dict[str, object]] = []
    for name in ("robinswood-media-authority-2026-ledger.jsonl", "robinswood-pme-hdf-audited-mailer-ledger.jsonl"):
        ledger_path = ROOT / name
        if not ledger_path.exists():
            continue
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            mid = r.get("gmailMessageId")
            if mid and (r.get("event") == "sent" or r.get("status") in ("sent", "sent_verified", "sent_needs_manual_verification")):
                rows.append(
                    {
                        "messageId": str(mid),
                        "email": r.get("email") or r.get("recipientEmail") or "",
                        "subject": r.get("subject"),
                        "thread": r.get("threadId") or r.get("gmailThreadId"),
                        "campaign": r.get("campaignId"),
                        "sentAt": r.get("sentAt") or r.get("generatedAt"),
                    }
                )

    use_legacy = allow_legacy_gmail_read()
    client = None if use_legacy else default_sovereign_client(sovereign_client)
    gateway = transport.Gateway() if use_legacy else None

    for row in [r for r in rows if str(r["messageId"]) not in checked_map][:limit]:
        mid = str(row["messageId"])
        email_val = str(row["email"]).lower()
        try:
            if client is not None:
                m = find_gmail_artifact_by_id(client, mid)
                if m is None:
                    raise LookupError("sovereign_artifact_not_found")
            else:
                if gateway is None:
                    raise RuntimeError("legacy_gateway_unavailable")
                m = gateway.get(mid)
            checks = {
                "SENT": "SENT" in (m.get("labelIds") if isinstance(m.get("labelIds"), list) else []),
                "recipient": transport.addresses(transport.header(m, "To")) == [email_val],
                "sender": transport.addresses(transport.header(m, "From")) == [transport.SENDER],
                "subject": transport.header(m, "Subject") == row["subject"],
                "thread": not row["thread"] or m.get("threadId") == row["thread"],
                "timestamp": abs(int(str(m["internalDate"])) / 1000 - transport.dt(str(row["sentAt"])).timestamp()) < 600,
            }
            payload = m.get("payload")
            payload_dict = payload if isinstance(payload, dict) else {}
            checked_map[mid] = {
                "campaign": row["campaign"],
                "expectedRecipientSha256": transport.digest(email_val),
                "checks": checks,
                "ok": all(checks.values()),
                "actualThreadId": m.get("threadId"),
                "actualInternalDate": m["internalDate"],
                "bodySha256": transport.digest(transport.plain(payload_dict)),
                "bodyVerification": "historical_body_not_in_ledger_no_exact_body_claim",
            }
        except Exception as exc:
            checked_map[mid] = {
                "campaign": row["campaign"],
                "ok": False,
                "error": type(exc).__name__,
                "replayForbidden": True,
            }
        result["updatedAt"] = datetime.now(UTC).isoformat()
        transport.save(OUT, result)

    total = len({str(r["messageId"]) for r in rows})
    checked_count = len(checked_map)
    verified = sum(isinstance(x, dict) and x.get("ok") is True for x in checked_map.values())
    result.update(
        totalUniqueHistoricalMessages=total,
        completed=checked_count == total,
        verified=verified,
        unverified=checked_count - verified,
        historicalHDF={"sent": 48, "hardBounces": 5, "rate": 5 / 48, "reset": False},
        legacySenderSecurityDisposition=(
            "quarantined_legacy_lane; new signed contract uses durable reservation, explicit signature and exact Gmail read-back"
        ),
    )
    transport.save(OUT, result)
    return {k: result[k] for k in ("totalUniqueHistoricalMessages", "completed", "verified", "unverified", "newExternalSends")}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    args = ap.parse_args()
    print(json.dumps(run(min(max(args.limit, 1), 30))))
