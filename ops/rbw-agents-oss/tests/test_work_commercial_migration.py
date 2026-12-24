"""Tests unitaires et validation exhaustive 23/23 de la migration OSS Sellsy -> Work API v1."""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

OSS_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(OSS_ROOT / "scripts")
LIB_DIR = str(OSS_ROOT / "scripts" / "lib")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

from work_cash_collection_board import build_finance_report
from work_commercial_client import WorkCommercialClient
from work_gtm_crm_intake import build_pipeline_board, run_intake_prospect


class TestWorkCommercialMigration(unittest.TestCase):
    def test_cutover_map_covers_all_23_legacy_agents(self) -> None:
        manifest_path = OSS_ROOT / "config" / "agents-v2" / "work-commercial-cutover-map.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        mapped_ids = {entry["legacy_agent_id"] for entry in manifest["agents"]}
        self.assertEqual(manifest["total_legacy_agents"], 23)
        self.assertEqual(len(manifest["agents"]), 23)

        disk_ids: set[str] = set()
        for lane in ("finance_inqom", "revenue_ops"):
            for p in glob.glob(str(OSS_ROOT / "config" / "agents-v2" / "generated" / lane / "*.json")):
                name = os.path.basename(p)
                if "sellsy" in name or "ruby" in name:
                    disk_ids.add(json.loads(Path(p).read_text(encoding="utf-8"))["id"])

        self.assertEqual(mapped_ids, disk_ids)

    def test_finance_board_and_rubypayeur_scan(self) -> None:
        client = MagicMock(spec=WorkCommercialClient)
        client.get_invoicing_metrics.return_value = {
            "issuedCount": 1846,
            "collectedTtcCents": 178525631,
            "outstandingTtcCents": 30032400,
            "creditNotesCount": 142,
        }
        client.list_invoices.return_value = [{"invoice": {"id": "inv-1"}}]
        client.get_dunning_queue.return_value = [
            {
                "event": {
                    "invoiceId": "inv-1",
                    "stage": "j30_formal_notice",
                    "status": "pending_approval",
                    "requiresHumanApproval": True,
                    "recipientEmail": None,
                    "recoveryCaseId": None,
                },
                "invoiceNumber": "FC-02000",
                "companyName": "ACME ETI",
                "amountDueCents": 120000,
                "dueDate": "2026-10-01",
            }
        ]
        client.list_recovery_cases.return_value = [{"reference": "RBW-FC-01000"}]
        client.get_cutover_readiness.return_value = {"blockersForCancellation": []}

        board = build_finance_report(client, "board")
        self.assertEqual(board["status"], "ok")
        summary = board["summary"]
        assert isinstance(summary, dict)
        self.assertEqual(summary["c7_protected_count"], 1)
        self.assertEqual(summary["recovery_candidates_count"], 1)

        scan = build_finance_report(client, "rubypayeur-scan")
        self.assertEqual(scan["agent_id"], "work-rubypayeur-candidate-scan")
        self.assertEqual(scan["mutation_mode"], "prepare_only")

    def test_gtm_pipeline_board_and_c7_intake(self) -> None:
        client = MagicMock(spec=WorkCommercialClient)
        client.get_pipeline.return_value = [
            {"stage": "proposal", "count": 2, "totalAmountHtCents": 885000, "weightedAmountHtCents": 619500}
        ]
        client.list_companies.return_value = {
            "total": 491,
            "items": [{"id": "c1", "name": "ACME", "siren": "825259476", "email": None, "segment": "eti"}],
        }
        client.lookup_sirene.return_value = {
            "siren": "552032534",
            "siret": "55203253400012",
            "vatNumber": "FR11552032534",
            "name": "GRAND GROUPE ETI",
            "companyCategory": "ETI",
            "address": {"line1": "1 rue Test", "postalCode": "75001", "city": "Paris", "country": "FR"},
        }
        client.create_or_find_company.return_value = ({"id": "comp-123"}, True)
        client.create_contact.return_value = {"id": "ct-456"}

        board = build_pipeline_board(client)
        summary = board["summary"]
        assert isinstance(summary, dict)
        self.assertEqual(summary["open_opportunities_count"], 2)
        self.assertEqual(summary["c7_protected_companies_in_sample"], 1)

        args = argparse.Namespace(
            name="GRAND GROUPE ETI",
            siren="552032534",
            email="dir@eti.example",
            segment="pme",
            contact_first="Claire",
            contact_last="Durand",
            salutation="Mme",
            position="DG",
            note="Prospect qualifié",
            dry_run=False,
        )
        res = run_intake_prospect(client, args)
        self.assertEqual(res["segment"], "eti")
        self.assertTrue(res["company_created"])
        self.assertEqual(res["contact_id"], "ct-456")

    def test_api_key_env_priority_and_rbw_fallback(self) -> None:
        with patch.dict(
            os.environ,
            {"WORK_API_KEY": "primary-key", "RBW_WORK_API_KEY": "fallback-key"},
            clear=True,
        ):
            self.assertEqual(WorkCommercialClient().api_key, "primary-key")

        with patch.dict(os.environ, {"RBW_WORK_API_KEY": "fallback-key"}, clear=True):
            self.assertEqual(WorkCommercialClient().api_key, "fallback-key")

        with patch.dict(
            os.environ,
            {"WORK_API_KEY": "", "RBW_WORK_API_KEY": "fallback-key"},
            clear=True,
        ):
            self.assertEqual(WorkCommercialClient().api_key, "fallback-key")

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(WorkCommercialClient().api_key, "")

        with patch.dict(
            os.environ,
            {"WORK_API_KEY": "primary-key", "RBW_WORK_API_KEY": "fallback-key"},
            clear=True,
        ):
            self.assertEqual(WorkCommercialClient(api_key="explicit-key").api_key, "explicit-key")
            self.assertEqual(WorkCommercialClient(api_key="").api_key, "")


if __name__ == "__main__":
    unittest.main()
