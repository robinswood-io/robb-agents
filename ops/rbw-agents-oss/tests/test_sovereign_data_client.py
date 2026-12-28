"""Tests unitaires stricts pour Piste 4A (client souverain, politique S3 OCR-first, zéro lecture Gmail directe)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from unittest.mock import patch
from urllib.parse import urlsplit

OSS_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(OSS_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from lib.rbw_sovereign_crypto import (
    HttpResponseData,
    sanitize_outbox_payload,
    sign_s3_sigv4,
)
from lib.rbw_sovereign_data_client import (
    RbwSovereignDataClient,
    SovereignDataError,
)
from lib.sovereign_audio_ingest import (
    legacy_manifest_mirror_enabled,
    persist_audio_and_transcript,
)


class _FakeCursor:
    def __init__(self, rows: list[tuple[object, ...]], columns: list[str]) -> None:
        self._rows = rows
        self._columns = columns
        self.executed: list[tuple[str, Sequence[object] | None]] = []

    @property
    def description(self) -> Sequence[object] | None:
        return [(col,) for col in self._columns]

    def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        self.executed.append((query, params))
        return None

    def fetchone(self) -> tuple[object, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._rows)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
        return False


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
        return False


class TestRbwSovereignDataClient(unittest.TestCase):
    def test_should_persist_binary_s3_ocr_first_policy(self) -> None:
        client = RbwSovereignDataClient(
            files_bucket="rbw-files-raw",
            worm_bucket="rbw-worm-evidence",
        )
        self.assertEqual(
            client.should_persist_binary_s3(
                is_client_related=False,
                extracted_text_len=5000,
                is_probative_worm=True,
            ),
            "rbw-worm-evidence",
        )
        self.assertEqual(
            client.should_persist_binary_s3(
                is_client_related=True,
                extracted_text_len=12,
                is_probative_worm=False,
            ),
            "rbw-files-raw",
        )
        self.assertIsNone(
            client.should_persist_binary_s3(
                is_client_related=True,
                extracted_text_len=40,
                is_probative_worm=False,
            )
        )
        self.assertIsNone(
            client.should_persist_binary_s3(
                is_client_related=False,
                extracted_text_len=0,
                is_probative_worm=False,
            )
        )
        self.assertEqual(
            client.should_persist_binary_s3(
                is_client_related=True,
                extracted_text_len=80,
                is_probative_worm=False,
                min_text_chars=120,
            ),
            "rbw-files-raw",
        )

    def test_sign_s3_sigv4_and_put_s3_object(self) -> None:
        fixed_ts = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)
        signed = sign_s3_sigv4(
            method="PUT",
            url=urlsplit("http://127.0.0.1:8333/rbw-files-raw/audio/test.m4a"),
            headers={"Content-Type": "audio/mp4"},
            body=b"abc",
            region="eu-west-3",
            access_key_id="AKTEST",
            secret_access_key="SKTEST",
            timestamp=fixed_ts,
        )
        self.assertEqual(signed["x-amz-date"], "20261228T100000Z")
        self.assertIn("AWS4-HMAC-SHA256 Credential=AKTEST/20261228/eu-west-3/s3/aws4_request", signed["authorization"])
        self.assertIn("content-type;host;x-amz-content-sha256;x-amz-date", signed["authorization"])

        captured: list[tuple[str, str, bytes | None, Mapping[str, str]]] = []

        def fake_http(
            method: str,
            url: str,
            body: bytes | None,
            headers: Mapping[str, str],
            timeout: float,
        ) -> HttpResponseData:
            del timeout
            captured.append((method, url, body, headers))
            return HttpResponseData(status=200, body=b"", headers={"etag": '"etag-1"'})

        client = RbwSovereignDataClient(
            s3_endpoint="http://127.0.0.1:8333",
            s3_access_key_id="AKTEST",
            s3_secret_access_key="SKTEST",
            http_transport=fake_http,
        )
        res = client.put_s3_object(
            "rbw-files-raw",
            "audio/plaud/ab/test.m4a",
            b"audio-bytes",
            "audio/mp4",
            {"External Id": "rec-1"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["s3Bucket"], "rbw-files-raw")
        self.assertEqual(res["etag"], "etag-1")
        self.assertFalse(res["isWorm"])
        self.assertEqual(captured[0][0], "PUT")
        self.assertEqual(captured[0][1], "http://127.0.0.1:8333/rbw-files-raw/audio/plaud/ab/test.m4a")
        self.assertEqual(captured[0][3].get("x-amz-meta-external-id"), "rec-1")

        with self.assertRaises(SovereignDataError):
            client.put_s3_object("rbw-files-raw", "../escape.bin", b"x", "application/octet-stream")

    def test_search_artifacts_rest_and_mcp_sse_fallback(self) -> None:
        calls: list[str] = []

        def fake_rest_ok(
            method: str,
            url: str,
            body: bytes | None,
            headers: Mapping[str, str],
            timeout: float,
        ) -> HttpResponseData:
            del method, body, headers, timeout
            calls.append(url)
            return HttpResponseData(
                status=200,
                body=json.dumps({"hits": [{"external_id": "m1"}]}).encode("utf-8"),
                headers={"content-type": "application/json"},
            )

        client = RbwSovereignDataClient(api_url="http://127.0.0.1:4103", api_token="tok-test", http_transport=fake_rest_ok)
        res = client.search_artifacts("facture atria", source_kinds=["gmail"], limit=10)
        self.assertEqual(calls, ["http://127.0.0.1:4103/v1/enterprise/search"])
        self.assertEqual(res["hits"], [{"external_id": "m1"}])

        calls.clear()

        def fake_mcp_sse(
            method: str,
            url: str,
            body: bytes | None,
            headers: Mapping[str, str],
            timeout: float,
        ) -> HttpResponseData:
            del method, body, headers, timeout
            calls.append(url)
            if url.endswith("/v1/enterprise/search"):
                return HttpResponseData(status=404, body=b"not found", headers={})
            rpc_result = {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": json.dumps({"hits": [{"external_id": "m2"}]})}]},
            }
            sse = f"event: message\ndata: {json.dumps(rpc_result)}\n\n".encode()
            return HttpResponseData(status=200, body=sse, headers={"content-type": "text/event-stream"})

        client_mcp = RbwSovereignDataClient(api_url="http://127.0.0.1:4103", http_transport=fake_mcp_sse)
        res_mcp = client_mcp.search_artifacts("plaud", source_kinds=["plaud"], include_cold_archive=True)
        self.assertEqual(calls, ["http://127.0.0.1:4103/v1/enterprise/search", "http://127.0.0.1:4103/mcp"])
        self.assertEqual(res_mcp["hits"], [{"external_id": "m2"}])

    def test_list_email_artifacts_pg_and_api_fallback(self) -> None:
        cursor = _FakeCursor(
            rows=[("uuid-1", "robinswood", "gmail", "gmail", "ext-1", "thr-1", "Sujet", "Extrait")],
            columns=["id", "tenant_id", "source_kind", "provider_slug", "external_id", "parent_external_id", "title", "snippet"],
        )
        conn = _FakeConnection(cursor)
        client_pg = RbwSovereignDataClient(
            database_url="postgresql://fake/db",
            pg_connector=lambda _url: conn,
        )
        rows = client_pg.list_email_artifacts(provider_slug="gmail", since_iso="2026-12-01T00:00:00Z", limit=20)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["external_id"], "ext-1")
        self.assertIn("acl_visibility <> 'personal_vault'", cursor.executed[0][0])

        def fake_api(
            method: str,
            url: str,
            body: bytes | None,
            headers: Mapping[str, str],
            timeout: float,
        ) -> HttpResponseData:
            del method, url, body, headers, timeout
            return HttpResponseData(
                status=200,
                body=json.dumps({"hits": [{"external_id": "ext-2", "provider_slug": "gmail"}]}).encode("utf-8"),
                headers={"content-type": "application/json"},
            )

        client_api = RbwSovereignDataClient(database_url="", http_transport=fake_api)
        rows_api = client_api.list_email_artifacts(provider_slug="gmail", limit=5)
        self.assertEqual(rows_api[0]["external_id"], "ext-2")

    def test_upsert_artifact_enforces_personal_vault_no_plaintext(self) -> None:
        cursor = _FakeCursor(rows=[("art-vault-1",)], columns=["id"])
        conn = _FakeConnection(cursor)
        client = RbwSovereignDataClient(database_url="postgresql://fake/db", pg_connector=lambda _url: conn)

        with self.assertRaises(SovereignDataError):
            client.upsert_artifact_and_outbox(
                {
                    "source_kind": "gmail",
                    "provider_slug": "gmail",
                    "external_id": "msg-secret",
                    "title": "Secret",
                    "acl_visibility": "personal_vault",
                }
            )

        res = client.upsert_artifact_and_outbox(
            {
                "source_kind": "gmail",
                "provider_slug": "gmail",
                "external_id": "msg-secret",
                "title": "Rendez-vous privé",
                "snippet": "Détail confidentiel",
                "full_text": "Contenu privé à ne jamais stocker en clair",
                "acl_visibility": "personal_vault",
                "owner_actor_email": "thibault@robinswood.io",
            }
        )
        self.assertEqual(res["status"], "upserted")
        self.assertTrue(res["isVault"])
        self.assertTrue(conn.committed)

        artifact_params = cursor.executed[0][1]
        assert artifact_params is not None
        self.assertEqual(artifact_params[5], "[personal_vault:gmail]")
        self.assertEqual(artifact_params[6], "[personal_vault]")
        self.assertIsNone(artifact_params[7])

        outbox_params = cursor.executed[1][1]
        assert outbox_params is not None
        outbox_json = str(outbox_params[7])
        self.assertNotIn("Contenu privé", outbox_json)
        self.assertNotIn("Rendez-vous privé", outbox_json)

    def test_sanitize_outbox_payload_strips_secrets_and_bodies(self) -> None:
        cleaned = sanitize_outbox_payload(
            {
                "title": "Note",
                "full_text": "should be dropped",
                "bodyText": "also dropped",
                "token": "secret-token",
                "snippet": "Bearer abcdefghijklmnop",
            },
            is_vault=False,
        )
        self.assertNotIn("full_text", cleaned)
        self.assertNotIn("bodyText", cleaned)
        self.assertNotIn("token", cleaned)
        self.assertEqual(cleaned["snippet"], "[REDACTED]")

    def test_sovereign_audio_ingest_s3_pg_and_manifest_default_off(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RBW_LEGACY_MANIFEST_MIRROR", None)
            self.assertFalse(legacy_manifest_mirror_enabled())

        cursor = _FakeCursor(rows=[("art-plaud-1",)], columns=["id"])
        conn = _FakeConnection(cursor)
        put_urls: list[str] = []

        def fake_http(
            method: str,
            url: str,
            body: bytes | None,
            headers: Mapping[str, str],
            timeout: float,
        ) -> HttpResponseData:
            del body, headers, timeout
            if method == "PUT":
                put_urls.append(url)
                return HttpResponseData(status=200, body=b"", headers={"etag": '"e1"'})
            return HttpResponseData(status=404, body=b"", headers={})

        client = RbwSovereignDataClient(
            database_url="postgresql://fake/db",
            s3_endpoint="http://127.0.0.1:8333",
            s3_access_key_id="AK",
            s3_secret_access_key="SK",
            http_transport=fake_http,
            pg_connector=lambda _url: conn,
        )
        with tempfile.NamedTemporaryFile(suffix=".m4a") as tmp:
            tmp.write(b"fake-m4a-audio")
            tmp.flush()
            receipt = persist_audio_and_transcript(
                external_id="plaud-123",
                title="Réunion client Atria",
                audio_path=Path(tmp.name),
                transcript_text="Bonjour, voici la transcription structurée.",
                summary_text="Résumé Atria",
                organization_hint="ATRIA",
                is_client_related=True,
                client=client,
            )
        self.assertEqual(receipt["status"], "persisted")
        self.assertEqual(receipt["s3Bucket"], "rbw-files-raw")
        self.assertEqual(receipt["artifactId"], "art-plaud-1")
        self.assertIsNotNone(receipt["outboxEventId"])
        self.assertFalse(receipt["legacyManifestMirror"])
        self.assertEqual(len(put_urls), 1)
        self.assertEqual(len(cursor.executed), 3)

    def test_zero_direct_gmail_reads_by_default_across_migrated_scripts(self) -> None:
        from lib import approved_gmail_send, inbound_mail_gmail

        with patch.dict(os.environ, {"RBW_ALLOW_LEGACY_GMAIL_READ": "0"}, clear=False):
            self.assertFalse(inbound_mail_gmail.legacy_gmail_read_enabled())
            self.assertFalse(approved_gmail_send.legacy_gmail_read_enabled())

            with (
                patch("lib.inbound_mail_gmail.requests.get") as mock_get,
                patch.object(
                    RbwSovereignDataClient,
                    "list_email_artifacts",
                    return_value=[{"external_id": "m-42", "parent_external_id": "t-42", "title": "Hello", "snippet": "Hi"}],
                ),
            ):
                refs = inbound_mail_gmail.list_messages("unused-token", "in:inbox", max_results=5)
                msg = inbound_mail_gmail.get_message("unused-token", "m-42")
                thread = inbound_mail_gmail.get_thread("unused-token", "t-42")
                att = inbound_mail_gmail.fetch_attachment_bytes("unused-token", "m-42", "att-1")
                mock_get.assert_not_called()

            self.assertEqual(refs[0]["id"], "m-42")
            self.assertEqual(msg["threadId"], "t-42")
            self.assertEqual(len(thread["messages"]) if isinstance(thread["messages"], list) else 0, 1)
            self.assertEqual(att, b"")

        self.assertTrue(callable(approved_gmail_send.send_approved))
        self.assertTrue(callable(approved_gmail_send.create_draft))
        self.assertTrue(callable(approved_gmail_send.apply_label))

        for rel_name in ("inbound_email_sellsy_task_sync.mjs", "mail_autonomy_guard.py"):
            content = (OSS_ROOT / "scripts" / rel_name).read_text(encoding="utf-8")
            self.assertNotIn("gmail.googleapis.com", content)


if __name__ == "__main__":
    unittest.main()
