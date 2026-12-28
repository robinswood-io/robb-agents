"""Tests unitaires stricts pour la Piste 4B (PG19 state store, zéro SQLite, zéro JSON plat par défaut)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Self
from unittest.mock import patch

OSS_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = OSS_ROOT / "scripts"
PACKAGES_DIR = OSS_ROOT / "packages"
ORCH_DIR = OSS_ROOT / "apps" / "orchestrator-temporal"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import evergreen_queue_continuity as continuity
import evergreen_sender_pilot as sender_pilot
import outbound_sender_guard as guard
import robinswood_evergreen_audit as audit
import robinswood_evergreen_france as evergreen
from lib.rbw_campaign_pg_adapter import CampaignStateStore, email_sha256
from lib.rbw_pg_state_store import (
    STATE_STORE_DDL,
    InMemoryPgStateStore,
    PgStateStore,
    PgStateStoreError,
    load_legacy_sqlite_rows_readonly,
)
from lib.rbw_sovereign_crypto import JsonDict

REPO_ROOT = OSS_ROOT.parents[1]
SEND_TIME = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)


def _load_module_from_path(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot_load_module:{path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_raw(op: str = "op-pg-1", campaign: str = "robinswood-evergreen-france-pme", recipient: str = "alice@example.org", subject: str = "Test") -> str:
    msg = EmailMessage()
    msg["From"] = guard.SENDER
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{op}@robinswood.io>"
    msg["X-RBW-Operation"] = op
    msg["X-RBW-Campaign"] = campaign
    msg.set_content("Bonjour Alice,\n\nCorps validé.\n\nSignature\n")
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def _make_artifact(raw_data: str, ext_id: str = "gmail-1", thread_id: str = "thr-1", ts: datetime = SEND_TIME) -> JsonDict:
    parsed = guard.parse_raw(raw_data)
    body = parsed.get_body(preferencelist=("plain",))
    body_text = body.get_content() if body is not None else ""
    headers = [{"name": k, "value": str(v)} for k, v in parsed.items()]
    return {
        "external_id": ext_id,
        "parent_external_id": thread_id,
        "source_kind": "gmail",
        "provider_slug": "gmail",
        "title": str(parsed["Subject"]),
        "snippet": body_text[:120],
        "full_text": body_text,
        "source_updated_at": ts.isoformat().replace("+00:00", "Z"),
        "metadata_json": {
            "labelIds": ["SENT"],
            "internalDate": str(int(ts.timestamp() * 1000)),
            "headers": headers,
        },
    }


def _make_gmail_msg(raw_data: str, mid: str = "gmail-1", thread_id: str = "thr-1", ts: datetime = SEND_TIME) -> JsonDict:
    parsed = guard.parse_raw(raw_data)
    body = parsed.get_body(preferencelist=("plain",))
    body_text = body.get_content() if body is not None else ""
    return {
        "id": mid,
        "threadId": thread_id,
        "labelIds": ["SENT"],
        "internalDate": str(int(ts.timestamp() * 1000)),
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": k, "value": str(v)} for k, v in parsed.items()],
            "body": {"data": base64.urlsafe_b64encode(body_text.encode("utf-8")).decode("ascii")},
        },
    }


class _FakeSovereignClient:
    def __init__(self, artifacts: list[JsonDict]) -> None:
        self.artifacts = artifacts
        self.list_calls = 0
        self.search_calls = 0

    def list_email_artifacts(
        self,
        provider_slug: str | None = None,
        since_iso: str | None = None,
        limit: int = 100,
    ) -> list[JsonDict]:
        del provider_slug, since_iso
        self.list_calls += 1
        return self.artifacts[:limit]

    def search_artifacts(
        self,
        query: str,
        source_kinds: list[str] | tuple[str, ...] | None = None,
        limit: int = 50,
        include_cold_archive: bool = False,
    ) -> JsonDict:
        del query, source_kinds, include_cold_archive
        self.search_calls += 1
        return {"hits": self.artifacts[:limit]}


class _ForbidLegacyGateway:
    def __init__(self, sent_msg: JsonDict | None = None) -> None:
        self.sent_msg = sent_msg
        self.posts = 0

    def call(self, path: str) -> JsonDict:
        raise AssertionError(f"legacy_gmail_call_forbidden:{path}")

    def search(self, query: str) -> list[JsonDict]:
        raise AssertionError(f"legacy_gmail_search_forbidden:{query}")

    def get(self, message_id: str) -> JsonDict:
        if self.sent_msg is not None and self.sent_msg.get("id") == message_id:
            return self.sent_msg
        raise AssertionError(f"legacy_gmail_get_forbidden:{message_id}")


class _FakePgCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Sequence[object] | None]] = []

    def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        self.executed.append((query, params))
        return None

    def fetchone(self) -> tuple[object, ...] | None:
        return None

    def fetchall(self) -> list[tuple[object, ...]]:
        return []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
        return False


class _FakePgConnection:
    def __init__(self) -> None:
        self.cursor_obj = _FakePgCursor()
        self.commits = 0
        self.closed = False

    def cursor(self) -> _FakePgCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
        return False


class TestPgStateStoreMigration(unittest.TestCase):
    def test_ddl_declares_all_five_orion_tables(self) -> None:
        for table in (
            "orion.outbound_sender_guard_effects",
            "orion.outbound_sender_metadata",
            "orion.campaign_state_touches",
            "orion.oss_runtime_reports",
            "orion.oss_event_bridge_dedupe",
        ):
            self.assertIn(table, STATE_STORE_DDL)

    def test_zero_static_sqlite_imports_in_migrated_files(self) -> None:
        pattern = re.compile(r"(?:^\s*import\s+sqlite3\b|^\s*from\s+sqlite3\s+import\b|\bimport\s+.*,\s*sqlite3\b)", re.MULTILINE)
        targets = (
            SCRIPTS_DIR / "lib" / "rbw_pg_state_store.py",
            SCRIPTS_DIR / "lib" / "rbw_campaign_pg_adapter.py",
            SCRIPTS_DIR / "outbound_sender_guard.py",
            SCRIPTS_DIR / "robinswood_evergreen_audit.py",
            SCRIPTS_DIR / "robinswood_evergreen_france.py",
            SCRIPTS_DIR / "scotland_executive_conference_october.py",
            SCRIPTS_DIR / "scotland_conference_marketing.py",
            SCRIPTS_DIR / "evergreen_queue_continuity.py",
            SCRIPTS_DIR / "evergreen_sender_pilot.py",
            ORCH_DIR / "runtime_v2_bridge.py",
            ORCH_DIR / "event_bridge.py",
            PACKAGES_DIR / "rbw_agent_runtime" / "telemetry.py",
        )
        for path in targets:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(pattern.search(text), f"forbidden sqlite3 import in {path}")

    def test_pg_state_store_executes_parameterized_sql(self) -> None:
        conn = _FakePgConnection()
        store = PgStateStore("postgresql://fake/test", connection=conn)
        store.ensure_schema()
        store.insert_guard_effect(
            operation="op-1",
            campaign="robinswood-evergreen-france-pme",
            created_at=SEND_TIME.isoformat(),
            state="reserved",
            raw="raw-b64",
        )
        store.upsert_runtime_report(
            capability_id="cap-1",
            status="passed",
            ok=True,
            generated_at=SEND_TIME.isoformat(),
            report={"ok": True},
        )
        store.upsert_dedupe_event(
            event_key="ek-1",
            trigger_type="SessionEnd",
            legacy_id="cap-1",
            status="started",
            workflow_id="wf-1",
            ts_unix=1234.5,
        )
        store.enqueue_streamhouse_event(
            stream="oss_runtime_reports",
            event_type="runtime_v2.execution.passed",
            subject_id="cap-1",
            dedupe_key="dk-1",
            scope_key="service:rbw-agents-oss",
            entity_key="capability:cap-1",
            sanitized_payload={"body": "MUST_BE_STRIPPED", "status": "passed"},
        )
        self.assertGreaterEqual(conn.commits, 5)
        last_params = conn.cursor_obj.executed[-1][1]
        assert last_params is not None
        self.assertNotIn("MUST_BE_STRIPPED", str(last_params[7]))

    def test_legacy_sqlite_import_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {"RBW_LEGACY_SQLITE_READ_IMPORT": "0"}), self.assertRaises(PgStateStoreError):
            load_legacy_sqlite_rows_readonly(Path("/nonexistent.sqlite3"), "SELECT 1")

    def test_outbound_sender_guard_uses_sovereign_client_and_pg_store(self) -> None:
        raw_data = _make_raw()
        prior_raw = _make_raw(op="op-prior-0")
        sent_msg = _make_gmail_msg(raw_data, mid="gmail-sent-1", thread_id="thr-1")
        sov = _FakeSovereignClient([_make_artifact(prior_raw, ext_id="gmail-prior-0", thread_id="thr-0", ts=SEND_TIME - timedelta(minutes=20))])
        gw = _ForbidLegacyGateway(sent_msg=sent_msg)
        store = InMemoryPgStateStore()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RBW_ALLOW_LEGACY_GMAIL_READ": "0"}):
            res1 = guard.shared_send(
                gw,
                raw_data,
                None,
                lambda: {"id": "gmail-sent-1", "threadId": "thr-1"},
                ops=Path(tmp),
                t=SEND_TIME,
                store=store,
                sovereign_client=sov,
            )
            res2 = guard.shared_send(
                gw,
                raw_data,
                None,
                lambda: (_ for _ in ()).throw(AssertionError("should_deduplicate")),
                ops=Path(tmp),
                t=SEND_TIME,
                store=store,
                sovereign_client=sov,
            )
        self.assertEqual(res1["id"], "gmail-sent-1")
        self.assertTrue(res2.get("deduplicated"))
        self.assertGreaterEqual(sov.list_calls, 1)
        stored = store.get_guard_effect("op-pg-1")
        assert stored is not None
        self.assertEqual(stored["state"], "verified")

    def test_evergreen_audit_uses_sovereign_client_by_default(self) -> None:
        raw_data = _make_raw(op="aud-1", recipient="journalist@example.org", subject="Angle IA")
        sov = _FakeSovereignClient([_make_artifact(raw_data, ext_id="hist-msg-1", thread_id="thr-h1")])
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp)
            out_file = ops_dir / "product-campaigns/robinswood-evergreen-france/legacy-gmail-audit.json"
            ledger = ops_dir / "robinswood-media-authority-2026-ledger.jsonl"
            ledger.write_text(
                json.dumps(
                    {
                        "gmailMessageId": "hist-msg-1",
                        "event": "sent",
                        "email": "journalist@example.org",
                        "subject": "Angle IA",
                        "threadId": "thr-h1",
                        "campaignId": "robinswood-media-authority-2026",
                        "sentAt": SEND_TIME.isoformat(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with (
                patch.object(audit, "ROOT", ops_dir),
                patch.object(audit, "OUT", out_file),
                patch.dict(os.environ, {"RBW_ALLOW_LEGACY_GMAIL_READ": "0"}),
            ):
                summary = audit.run(limit=5, sovereign_client=sov)
        self.assertEqual(summary["totalUniqueHistoricalMessages"], 1)
        self.assertEqual(summary["verified"], 1)
        self.assertEqual(sov.search_calls, 1)

    def test_campaign_store_sender_pilot_and_queue_continuity(self) -> None:
        backend = InMemoryPgStateStore()
        store = CampaignStateStore(backend, campaign="robinswood-evergreen-france", namespace="evergreen")
        evergreen.put_candidate(
            store,
            {
                "email": "ceo@acme.invalid",
                "name": "Alice Martin",
                "company": "Acme",
                "siren": "552032534",
                "domain": "acme.invalid",
                "lane": "pme",
                "sourceUrls": ["https://acme.invalid/"],
            },
        )
        cand = store.get_item("candidate", email_sha256("ceo@acme.invalid"))
        assert cand is not None
        sender_pilot.bind(store, cand, guard.SENDER, sender_pilot.VERSION, SEND_TIME)
        binding = store.get_item("sender_binding", "552032534")
        assert binding is not None
        self.assertEqual(binding["sender"], guard.SENDER)
        sov = _FakeSovereignClient([])
        with patch.dict(os.environ, {"RBW_ALLOW_LEGACY_GMAIL_READ": "0"}):
            self.assertTrue(
                continuity.no_other_relationship(
                    _ForbidLegacyGateway(),
                    {"email": "ceo@acme.invalid", "message_id": "m1", "thread": "t1", "sent_at": SEND_TIME.isoformat()},
                    sovereign_client=sov,
                )
            )
        self.assertEqual(sov.search_calls, 1)

    def test_telemetry_runtime_v2_and_event_bridge_default_no_flat_files(self) -> None:
        store = InMemoryPgStateStore()
        tel_mod = _load_module_from_path("rbw_telemetry_direct_test", PACKAGES_DIR / "rbw_agent_runtime" / "telemetry.py")
        tel_dict = vars(tel_mod)
        append_event_fn = tel_dict["append_event"]
        runtime_attrs_fn = tel_dict["runtime_attributes"]

        pkg_stub = types.ModuleType("rbw_agent_runtime")
        cat_stub = types.ModuleType("rbw_agent_runtime.catalog")
        exec_stub = types.ModuleType("rbw_agent_runtime.execution")
        pol_stub = types.ModuleType("rbw_agent_runtime.policy")
        temp_stub = types.ModuleType("temporalio")
        temp_cli_stub = types.ModuleType("temporalio.client")

        class _DummyCatalog:
            def __init__(self, root: Path) -> None:
                self.root = root

            def manifest_entries(self) -> dict[str, dict[str, object]]:
                return {}

            def spec(self, legacy_id: str) -> None:
                del legacy_id

            def spec_hash(self, legacy_id: str) -> None:
                del legacy_id

            def cache_state(self) -> dict[str, object]:
                return {}

        class _DummyPolicy:
            pass

        class _DummyTemporalClient:
            pass

        vars(cat_stub)["CatalogRepository"] = _DummyCatalog
        vars(exec_stub)["execute_argv"] = lambda decision, extra_env=None: {"ok": True, "exitCode": 0}
        vars(pol_stub)["PolicyEngine"] = _DummyPolicy
        vars(temp_cli_stub)["Client"] = _DummyTemporalClient

        stub_modules: dict[str, types.ModuleType] = {
            "rbw_agent_runtime": pkg_stub,
            "rbw_agent_runtime.catalog": cat_stub,
            "rbw_agent_runtime.execution": exec_stub,
            "rbw_agent_runtime.policy": pol_stub,
            "rbw_agent_runtime.telemetry": tel_mod,
            "temporalio": temp_stub,
            "temporalio.client": temp_cli_stub,
        }

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"RBW_LEGACY_JSON_MIRROR": "0"}), patch.dict(sys.modules, stub_modules):
            tel_path = Path(tmp) / "events.jsonl"
            append_event_fn(
                tel_path,
                "rbw.agent.preflight",
                runtime_attrs_fn(legacy_id="agent-1", backend="argv", policy_mode="shadow", decision="allow", risk_class="low"),
                store=store,
                body="should_be_removed",
            )
            self.assertFalse(tel_path.exists())
            self.assertEqual(len(store.outbox_events), 1)
            only_evt = next(iter(store.outbox_events.values()))
            req = only_evt["request_json"]
            assert isinstance(req, dict)
            data_field = req.get("data")
            self.assertTrue(not isinstance(data_field, dict) or "body" not in data_field)

            rt_mod = _load_module_from_path("runtime_v2_bridge_test", ORCH_DIR / "runtime_v2_bridge.py")
            rt_dict = vars(rt_mod)
            write_fn = rt_dict["_write_runtime_report"]
            with patch.object(rt_mod, "_RUNTIME_REPORTS", Path(tmp) / "rt-reports"):
                report: Mapping[str, object] = write_fn(
                    {"legacy_id": "cap-rt-1", "backend": "argv", "policy_mode": "shadow", "decision": "allow", "env": {}},
                    {"ok": True, "exitCode": 0, "timeout": False, "businessFailure": False, "stdoutBytes": 12, "stderrBytes": 0},
                    stage="execution",
                    store=store,
                )
            self.assertTrue(report["ok"])
            self.assertFalse((Path(tmp) / "rt-reports").exists())
            self.assertIsNotNone(store.get_runtime_report("cap-rt-1"))

            eb_mod = _load_module_from_path("event_bridge_test", ORCH_DIR / "event_bridge.py")
            eb_dict = vars(eb_mod)
            append_dedupe = eb_dict["_append_dedupe_ledger"]
            load_dedupe = eb_dict["_load_recent_dedupe_keys"]
            ledger_file = Path(tmp) / "event-bridge-dedupe.jsonl"
            with patch.object(eb_mod, "DEDUPE_LEDGER", ledger_file):
                append_dedupe("key-abc", "SessionEnd", "cap-rt-1", "started", "wf-1", store=store, ts_unix=time.time())
                loaded = load_dedupe(store=store)
            self.assertFalse(ledger_file.exists())
            self.assertIn("key-abc", loaded)

    def test_data_architecture_policy_v1_valid(self) -> None:
        policy = json.loads((REPO_ROOT / "bmad" / "data-architecture-policy.json").read_text(encoding="utf-8"))
        allowed_root_keys = {"schema_version", "project", "data_profile", "not_applicable_reason", "oltp", "streamhouse", "lakehouse", "object_storage", "exceptions"}
        self.assertEqual(policy["schema_version"], 1)
        self.assertTrue(set(policy.keys()) <= allowed_root_keys)
        self.assertLessEqual(len(str(policy["not_applicable_reason"])), 300)
        self.assertGreaterEqual(len(str(policy["not_applicable_reason"])), 15)


if __name__ == "__main__":
    unittest.main()
