#!/usr/bin/env python3
"""Agent GTM / Prospection natif Work (remplace les 18 agents revenue_ops Sellsy).

Supporte l'audit pipeline (pipeline-board) et l'intake prospect idempotent enrichi SIRENE.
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


def _to_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, (float, str)):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def build_pipeline_board(client: WorkCommercialClient) -> JsonDict:
    now_iso = dt.datetime.now(dt.UTC).isoformat()
    pipeline = client.get_pipeline()
    companies = client.list_companies(limit=100)
    raw_items = companies.get("items", [])
    items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []

    missing_siren = sum(1 for c in items if not c.get("siren"))
    missing_email = sum(1 for c in items if not c.get("email"))
    eti_protected = sum(1 for c in items if c.get("segment") in ("eti", "dg_protected"))
    total_opps = sum(_to_int(col.get("count", 0)) for col in pipeline)
    total_ht_cents = sum(_to_int(col.get("totalAmountHtCents", 0)) for col in pipeline)
    weighted_ht_cents = sum(_to_int(col.get("weightedAmountHtCents", 0)) for col in pipeline)

    return {
        "schema_version": "runtime-v2-execution-report-v1",
        "agent_id": "work-pipeline-hygiene-board",
        "source_system": "work_api_v1",
        "mode": "pipeline-board",
        "mutation_mode": "prepare_only",
        "observed_at": now_iso,
        "status": "ok",
        "summary": {
            "open_opportunities_count": total_opps,
            "pipeline_ht_cents": total_ht_cents,
            "weighted_pipeline_ht_cents": weighted_ht_cents,
            "companies_total": companies.get("total", len(items)),
            "companies_sample_missing_siren": missing_siren,
            "companies_sample_missing_email": missing_email,
            "c7_protected_companies_in_sample": eti_protected,
        },
        "stages": [
            {
                "stage": col.get("stage"),
                "count": col.get("count", 0),
                "total_ht_cents": col.get("totalAmountHtCents", 0),
            }
            for col in pipeline
        ],
    }


def run_intake_prospect(client: WorkCommercialClient, args: argparse.Namespace) -> JsonDict:
    sirene_data: JsonDict | None = None
    if args.siren:
        sirene_data = client.lookup_sirene(args.siren)

    name = str((sirene_data or {}).get("name") or args.name)
    raw_siren = (sirene_data or {}).get("siren")
    siren = str(raw_siren) if raw_siren else (args.siren if args.siren and len(args.siren) == 9 else None)
    raw_siret = (sirene_data or {}).get("siret")
    siret = str(raw_siret) if raw_siret else None
    raw_vat = (sirene_data or {}).get("vatNumber")
    vat_number = str(raw_vat) if raw_vat else None
    category = str((sirene_data or {}).get("companyCategory") or "").upper()
    segment = "eti" if category in ("ETI", "GE") else str(args.segment)
    raw_addr = (sirene_data or {}).get("address")
    billing_address = (
        {str(k): str(v) for k, v in raw_addr.items()} if isinstance(raw_addr, dict) else None
    )

    if args.dry_run:
        return {
            "schema_version": "runtime-v2-execution-report-v1",
            "agent_id": "work-prospect-crm-intake",
            "status": "ok",
            "dry_run": True,
            "planned_company": {
                "name": name,
                "siren": siren,
                "siret": siret,
                "vatNumber": vat_number,
                "segment": segment,
                "email": args.email,
            },
        }

    company, created = client.create_or_find_company(
        name=name,
        siren=siren,
        siret=siret,
        vat_number=vat_number,
        email=args.email,
        segment=segment,
        notes=args.note,
        billing_address=billing_address,
    )
    company_id = str(company["id"])
    contact_created: JsonDict | None = None
    if args.contact_last:
        contact_created = client.create_contact(
            company_id=company_id,
            first_name=args.contact_first or "",
            last_name=args.contact_last,
            email=args.email,
            salutation=args.salutation,
            position=args.position,
        )
    if args.note:
        client.create_activity(company_id=company_id, body_text=args.note, kind="note")

    return {
        "schema_version": "runtime-v2-execution-report-v1",
        "agent_id": "work-prospect-crm-intake",
        "status": "ok",
        "dry_run": False,
        "company_id": company_id,
        "company_created": created,
        "segment": segment,
        "contact_id": contact_created.get("id") if contact_created is not None else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Work native GTM / CRM intake & pipeline board")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--out", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("pipeline-board")

    intake = sub.add_parser("intake-prospect")
    intake.add_argument("--name", required=True)
    intake.add_argument("--siren", default=None)
    intake.add_argument("--email", default=None)
    intake.add_argument("--segment", choices=("pme", "eti", "dg_protected"), default="pme")
    intake.add_argument("--contact-first", default=None)
    intake.add_argument("--contact-last", default=None)
    intake.add_argument("--salutation", default=None)
    intake.add_argument("--position", default=None)
    intake.add_argument("--note", default=None)
    intake.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    client = WorkCommercialClient(base_url=args.base_url)
    report = (
        build_pipeline_board(client)
        if args.command == "pipeline-board"
        else run_intake_prospect(client, args)
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
