#!/usr/bin/env python3
"""Agent Finance natif Work (remplace sellsy-cash-collection-board & rubypayeur-*).

Mode prepare-only strict : aucune escalade externe ni relance automatique C7.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
LIB_DIR = str(SCRIPT_DIR / "lib")
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

from work_commercial_client import JsonDict, WorkCommercialClient


def _event_of(item: JsonDict) -> JsonDict:
    raw = item.get("event")
    return raw if isinstance(raw, dict) else {}


def build_finance_report(client: WorkCommercialClient, mode: str) -> JsonDict:
    now_iso = dt.datetime.now(dt.UTC).isoformat()
    metrics = client.get_invoicing_metrics()
    dunning_queue = client.get_dunning_queue()
    recovery_cases = client.list_recovery_cases()
    readiness = client.get_cutover_readiness()

    c7_protected = [
        item for item in dunning_queue if _event_of(item).get("requiresHumanApproval") is True
    ]
    missing_email = [
        item for item in dunning_queue if not _event_of(item).get("recipientEmail")
    ]
    recovery_candidates = [
        {
            "invoice_id": _event_of(item).get("invoiceId"),
            "invoice_number": item.get("invoiceNumber"),
            "company_name": item.get("companyName"),
            "amount_due_cents": item.get("amountDueCents"),
            "due_date": item.get("dueDate"),
            "requires_human_approval": _event_of(item).get("requiresHumanApproval", True),
        }
        for item in dunning_queue
        if _event_of(item).get("stage") == "j30_formal_notice"
        and _event_of(item).get("status") == "pending_approval"
        and not _event_of(item).get("recoveryCaseId")
    ]

    report: JsonDict = {
        "schema_version": "runtime-v2-execution-report-v1",
        "agent_id": (
            "work-rubypayeur-candidate-scan" if mode == "rubypayeur-scan" else "work-cash-collection-board"
        ),
        "source_system": "work_api_v1",
        "mode": mode,
        "mutation_mode": "prepare_only",
        "observed_at": now_iso,
        "status": "ok",
        "summary": {
            "issued_invoices_count": metrics.get("issuedCount", 0),
            "collected_ttc_cents": metrics.get("collectedTtcCents", 0),
            "outstanding_ttc_cents": metrics.get("outstandingTtcCents", 0),
            "credit_notes_count": metrics.get("creditNotesCount", 0),
            "dunning_queue_count": len(dunning_queue),
            "c7_protected_count": len(c7_protected),
            "dunning_missing_email_count": len(missing_email),
            "recovery_cases_count": len(recovery_cases),
            "recovery_candidates_count": len(recovery_candidates),
        },
        "recovery_candidates": recovery_candidates[:50],
        "readiness_blockers": readiness.get("blockersForCancellation", []),
    }
    if mode == "board":
        issued = client.list_invoices(status="issued", limit=120)
        report["sample_open_invoices_count"] = len(issued)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Work native cash collection & Rubypayeur scan (prepare-only)")
    parser.add_argument("--mode", choices=("board", "rubypayeur-scan"), default="board")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    client = WorkCommercialClient(base_url=args.base_url)
    report = build_finance_report(client, args.mode)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
