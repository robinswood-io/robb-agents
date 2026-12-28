"""Store d'état souverain PostgreSQL 19 (``orion.*``) remplaçant SQLite et JSON plats.

Supporte ``psycopg`` (v3) puis ``psycopg2``, configuré via ``RBW_CORE_DATABASE_URL``
ou ``ORION_DATABASE_URL``. ``InMemoryPgStateStore`` est strictement réservé aux tests
unitaires ou au mode explicite ``RBW_STATE_STORE_MODE=memory``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, Self, runtime_checkable

from lib.rbw_sovereign_crypto import (
    JsonDict,
    env_first,
    normalize_iso,
    now_iso,
    sanitize_outbox_payload,
    sha256_hex,
)

__all__ = [
    "STATE_STORE_DDL",
    "InMemoryPgStateStore",
    "PgStateStore",
    "PgStateStoreError",
    "PgStateStoreProtocol",
    "allow_legacy_gmail_read",
    "legacy_json_mirror_enabled",
    "legacy_sqlite_read_import_enabled",
    "load_legacy_sqlite_rows_readonly",
    "open_state_store",
]

STATE_STORE_DDL = """
CREATE SCHEMA IF NOT EXISTS orion;
CREATE TABLE IF NOT EXISTS orion.outbound_sender_guard_effects (
    operation TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    state TEXT NOT NULL,
    raw TEXT NOT NULL,
    thread TEXT,
    gmail_id TEXT,
    checks_json JSONB
);
CREATE TABLE IF NOT EXISTS orion.outbound_sender_metadata (
    id TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS orion.campaign_state_touches (
    id TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    recipient_sha256 TEXT,
    state TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_campaign_state_touches_campaign_state
    ON orion.campaign_state_touches (campaign, state);
CREATE INDEX IF NOT EXISTS idx_campaign_state_touches_recipient
    ON orion.campaign_state_touches (recipient_sha256);
CREATE TABLE IF NOT EXISTS orion.oss_runtime_reports (
    capability_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    ok BOOLEAN NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    report_json JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS orion.oss_event_bridge_dedupe (
    event_key TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL,
    legacy_id TEXT NOT NULL,
    status TEXT NOT NULL,
    workflow_id TEXT,
    ts_unix DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oss_event_bridge_dedupe_ts
    ON orion.oss_event_bridge_dedupe (ts_unix DESC);
"""


class PgStateStoreError(RuntimeError):
    """Erreur de configuration, connexion ou contrat du store d'état PG19."""


class _CursorProtocol(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...
    def fetchone(self) -> tuple[object, ...] | None: ...
    def fetchall(self) -> list[tuple[object, ...]]: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...


class _ConnectionProtocol(Protocol):
    def cursor(self) -> _CursorProtocol: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...


@runtime_checkable
class _PsycopgV3Protocol(Protocol):
    def connect(self, conninfo: str, autocommit: bool = False) -> _ConnectionProtocol: ...


@runtime_checkable
class _PsycopgV2Protocol(Protocol):
    def connect(self, dsn: str) -> _ConnectionProtocol: ...


class PgStateStoreProtocol(Protocol):
    def ensure_schema(self) -> None: ...
    def close(self) -> None: ...
    def get_guard_effect(self, operation: str) -> JsonDict | None: ...
    def list_unverified_guard_effects(self) -> list[JsonDict]: ...
    def insert_guard_effect(self, *, operation: str, campaign: str, created_at: str, state: str, raw: str, thread: str | None = None, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None: ...
    def update_guard_effect(self, operation: str, *, state: str, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None: ...
    def get_sender_metadata(self, message_id: str) -> JsonDict | None: ...
    def put_sender_metadata(self, message_id: str, payload: Mapping[str, object]) -> None: ...
    def get_campaign_record(self, record_id: str) -> JsonDict | None: ...
    def list_campaign_records(self, *, campaign: str | None = None, record_kind: str | None = None, state: str | None = None) -> list[JsonDict]: ...
    def upsert_campaign_record(self, *, record_id: str, campaign: str, state: str, payload: Mapping[str, object], recipient_email: str | None = None, recipient_sha256: str | None = None, updated_at: str | None = None) -> None: ...
    def delete_campaign_record(self, record_id: str) -> bool: ...
    def upsert_runtime_report(self, *, capability_id: str, status: str, ok: bool, generated_at: str, report: Mapping[str, object]) -> None: ...
    def get_runtime_report(self, capability_id: str) -> JsonDict | None: ...
    def load_recent_dedupe_keys(self, cutoff_unix: float) -> dict[str, float]: ...
    def upsert_dedupe_event(self, *, event_key: str, trigger_type: str, legacy_id: str, status: str, workflow_id: str | None, ts_unix: float) -> None: ...
    def enqueue_streamhouse_event(self, *, stream: str, event_type: str, subject_id: str, dedupe_key: str, scope_key: str, entity_key: str, sanitized_payload: Mapping[str, object]) -> JsonDict: ...


def allow_legacy_gmail_read() -> bool:
    return os.getenv("RBW_ALLOW_LEGACY_GMAIL_READ", "0").strip() == "1"


def legacy_sqlite_read_import_enabled() -> bool:
    return os.getenv("RBW_LEGACY_SQLITE_READ_IMPORT", "0").strip() == "1"


def legacy_json_mirror_enabled() -> bool:
    return os.getenv("RBW_LEGACY_JSON_MIRROR", "0").strip() == "1"


def _recipient_hash(email: str | None, explicit_sha: str | None) -> str | None:
    if explicit_sha:
        return explicit_sha.strip().lower()
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest() if email else None


def _coerce_json_dict(raw: object) -> JsonDict:
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
    return {}


def _iso_value(raw: object) -> str:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(raw) if raw is not None else now_iso()


def _effect_row(row: tuple[object, ...]) -> JsonDict:
    return {
        "operation": str(row[0]),
        "campaign": str(row[1]),
        "created_at": _iso_value(row[2]),
        "state": str(row[3]),
        "raw": str(row[4]),
        "thread": str(row[5]) if row[5] is not None else None,
        "gmail_id": str(row[6]) if row[6] is not None else None,
        "checks_json": _coerce_json_dict(row[7]) if row[7] is not None else None,
    }


def _campaign_row(row: tuple[object, ...]) -> JsonDict:
    return {
        "id": str(row[0]),
        "campaign": str(row[1]),
        "recipient_sha256": str(row[2]) if row[2] is not None else None,
        "state": str(row[3]),
        "payload_json": _coerce_json_dict(row[4]),
        "updated_at": _iso_value(row[5]),
    }


def _build_outbox_record(stream: str, event_type: str, subject_id: str, dedupe_key: str, scope_key: str, entity_key: str, sanitized_payload: Mapping[str, object]) -> tuple[str, str, str, str, JsonDict]:
    clean_dedupe = dedupe_key.strip()[:200]
    if not clean_dedupe:
        raise PgStateStoreError("invalid_dedupe_key")
    event_id = f"evt_{sha256_hex(clean_dedupe.encode('utf-8'))[:32]}"
    safe_payload = sanitize_outbox_payload(sanitized_payload, is_vault=False)
    payload_json = json.dumps(safe_payload, ensure_ascii=False, sort_keys=True)
    return event_id, clean_dedupe, payload_json, sha256_hex(payload_json.encode("utf-8")), safe_payload


def _connect_pg(database_url: str) -> _ConnectionProtocol:
    try:
        mod_v3 = importlib.import_module("psycopg")
        if isinstance(mod_v3, _PsycopgV3Protocol):
            return mod_v3.connect(database_url, autocommit=False)
    except ModuleNotFoundError:
        pass
    try:
        mod_v2 = importlib.import_module("psycopg2")
        if isinstance(mod_v2, _PsycopgV2Protocol):
            return mod_v2.connect(database_url)
    except ModuleNotFoundError:
        pass
    raise PgStateStoreError("psycopg_missing: installer psycopg ou psycopg2")


class PgStateStore:
    """Implémentation PostgreSQL 19 (``orion.*``) avec connexion dédiée."""

    def __init__(self, database_url: str, *, connection: _ConnectionProtocol | None = None) -> None:
        cleaned = database_url.strip()
        if not cleaned and connection is None:
            raise PgStateStoreError("database_url_missing: RBW_CORE_DATABASE_URL/ORION_DATABASE_URL requis")
        self._database_url = cleaned
        self._conn = connection if connection is not None else _connect_pg(cleaned)

    def ensure_schema(self) -> None:
        with self._conn.cursor() as cur:
            cur.execute(STATE_STORE_DDL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def get_guard_effect(self, operation: str) -> JsonDict | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT operation, campaign, created_at, state, raw, thread, gmail_id, checks_json FROM orion.outbound_sender_guard_effects WHERE operation = %s", (operation,))
            row = cur.fetchone()
        return _effect_row(row) if row is not None else None

    def list_unverified_guard_effects(self) -> list[JsonDict]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT operation, campaign, created_at, state, raw, thread, gmail_id, checks_json FROM orion.outbound_sender_guard_effects WHERE state <> 'verified' ORDER BY created_at")
            return [_effect_row(r) for r in cur.fetchall()]

    def insert_guard_effect(self, *, operation: str, campaign: str, created_at: str, state: str, raw: str, thread: str | None = None, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None:
        checks_json = json.dumps(dict(checks), ensure_ascii=False) if checks is not None else None
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.outbound_sender_guard_effects (operation, campaign, created_at, state, raw, thread, gmail_id, checks_json) VALUES (%s, %s, %s::timestamptz, %s, %s, %s, %s, %s::jsonb)",
                (operation, campaign, normalize_iso(created_at), state, raw, thread, gmail_id, checks_json),
            )
        self._conn.commit()

    def update_guard_effect(self, operation: str, *, state: str, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None:
        checks_json = json.dumps(dict(checks), ensure_ascii=False) if checks is not None else None
        with self._conn.cursor() as cur:
            cur.execute(
                "UPDATE orion.outbound_sender_guard_effects SET state = %s, gmail_id = COALESCE(%s, gmail_id), checks_json = COALESCE(%s::jsonb, checks_json) WHERE operation = %s",
                (state, gmail_id, checks_json, operation),
            )
        self._conn.commit()

    def get_sender_metadata(self, message_id: str) -> JsonDict | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT payload_json FROM orion.outbound_sender_metadata WHERE id = %s", (message_id,))
            row = cur.fetchone()
        return _coerce_json_dict(row[0]) if row is not None else None

    def put_sender_metadata(self, message_id: str, payload: Mapping[str, object]) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.outbound_sender_metadata (id, payload_json) VALUES (%s, %s::jsonb) ON CONFLICT (id) DO UPDATE SET payload_json = EXCLUDED.payload_json",
                (message_id, json.dumps(dict(payload), ensure_ascii=False)),
            )
        self._conn.commit()

    def get_campaign_record(self, record_id: str) -> JsonDict | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT id, campaign, recipient_sha256, state, payload_json, updated_at FROM orion.campaign_state_touches WHERE id = %s", (record_id,))
            row = cur.fetchone()
        return _campaign_row(row) if row is not None else None

    def list_campaign_records(self, *, campaign: str | None = None, record_kind: str | None = None, state: str | None = None) -> list[JsonDict]:
        clauses: list[str] = []
        params: list[object] = []
        if campaign is not None:
            clauses.append("campaign = %s")
            params.append(campaign)
        if record_kind is not None:
            clauses.append("payload_json->>'kind' = %s")
            params.append(record_kind)
        if state is not None:
            clauses.append("state = %s")
            params.append(state)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn.cursor() as cur:
            cur.execute(f"SELECT id, campaign, recipient_sha256, state, payload_json, updated_at FROM orion.campaign_state_touches{where} ORDER BY updated_at ASC, id ASC", params)
            return [_campaign_row(r) for r in cur.fetchall()]

    def upsert_campaign_record(self, *, record_id: str, campaign: str, state: str, payload: Mapping[str, object], recipient_email: str | None = None, recipient_sha256: str | None = None, updated_at: str | None = None) -> None:
        rsha = _recipient_hash(recipient_email, recipient_sha256)
        ts = normalize_iso(updated_at) if updated_at else now_iso()
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.campaign_state_touches (id, campaign, recipient_sha256, state, payload_json, updated_at) VALUES (%s, %s, %s, %s, %s::jsonb, %s::timestamptz) "
                "ON CONFLICT (id) DO UPDATE SET campaign = EXCLUDED.campaign, recipient_sha256 = EXCLUDED.recipient_sha256, state = EXCLUDED.state, payload_json = EXCLUDED.payload_json, updated_at = EXCLUDED.updated_at",
                (record_id, campaign, rsha, state, json.dumps(dict(payload), ensure_ascii=False), ts),
            )
        self._conn.commit()

    def delete_campaign_record(self, record_id: str) -> bool:
        with self._conn.cursor() as cur:
            cur.execute("DELETE FROM orion.campaign_state_touches WHERE id = %s RETURNING id", (record_id,))
            deleted = cur.fetchone() is not None
        self._conn.commit()
        return deleted

    def upsert_runtime_report(self, *, capability_id: str, status: str, ok: bool, generated_at: str, report: Mapping[str, object]) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.oss_runtime_reports (capability_id, status, ok, generated_at, report_json) VALUES (%s, %s, %s, %s::timestamptz, %s::jsonb) "
                "ON CONFLICT (capability_id) DO UPDATE SET status = EXCLUDED.status, ok = EXCLUDED.ok, generated_at = EXCLUDED.generated_at, report_json = EXCLUDED.report_json",
                (capability_id, status, bool(ok), normalize_iso(generated_at), json.dumps(dict(report), ensure_ascii=False)),
            )
        self._conn.commit()

    def get_runtime_report(self, capability_id: str) -> JsonDict | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT capability_id, status, ok, generated_at, report_json FROM orion.oss_runtime_reports WHERE capability_id = %s", (capability_id,))
            row = cur.fetchone()
        if row is None:
            return None
        return {"capability_id": str(row[0]), "status": str(row[1]), "ok": bool(row[2]), "generated_at": _iso_value(row[3]), "report_json": _coerce_json_dict(row[4])}

    def load_recent_dedupe_keys(self, cutoff_unix: float) -> dict[str, float]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT event_key, ts_unix FROM orion.oss_event_bridge_dedupe WHERE ts_unix >= %s", (float(cutoff_unix),))
            return {str(k): float(t) for k, t in cur.fetchall() if isinstance(t, (int, float))}

    def upsert_dedupe_event(self, *, event_key: str, trigger_type: str, legacy_id: str, status: str, workflow_id: str | None, ts_unix: float) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.oss_event_bridge_dedupe (event_key, trigger_type, legacy_id, status, workflow_id, ts_unix) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (event_key) DO UPDATE SET status = EXCLUDED.status, workflow_id = COALESCE(EXCLUDED.workflow_id, orion.oss_event_bridge_dedupe.workflow_id), ts_unix = EXCLUDED.ts_unix",
                (event_key, trigger_type, legacy_id, status, workflow_id, float(ts_unix)),
            )
        self._conn.commit()

    def enqueue_streamhouse_event(self, *, stream: str, event_type: str, subject_id: str, dedupe_key: str, scope_key: str, entity_key: str, sanitized_payload: Mapping[str, object]) -> JsonDict:
        event_id, clean_dedupe, payload_json, payload_sha, _ = _build_outbox_record(stream, event_type, subject_id, dedupe_key, scope_key, entity_key, sanitized_payload)
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO orion.orion_streamhouse_outbox (event_id, stream, event_type, subject_id, dedupe_key, scope_key, entity_key, request_json, payload_sha256, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'pending') ON CONFLICT (dedupe_key) DO NOTHING",
                (event_id, stream.strip()[:120], event_type.strip()[:120], subject_id.strip()[:160], clean_dedupe, scope_key.strip()[:120], entity_key.strip()[:120], payload_json, payload_sha),
            )
        self._conn.commit()
        return {"eventId": event_id, "dedupeKey": clean_dedupe, "payloadSha256": payload_sha}


class InMemoryPgStateStore:
    """Miroir mémoire strictement réservé aux tests unitaires / ``RBW_STATE_STORE_MODE=memory``."""

    def __init__(self) -> None:
        self.effects: dict[str, JsonDict] = {}
        self.sender_metadata: dict[str, JsonDict] = {}
        self.campaign_records: dict[str, JsonDict] = {}
        self.runtime_reports: dict[str, JsonDict] = {}
        self.dedupe_events: dict[str, JsonDict] = {}
        self.outbox_events: dict[str, JsonDict] = {}

    def ensure_schema(self) -> None:
        return None

    def close(self) -> None:
        return None

    def get_guard_effect(self, operation: str) -> JsonDict | None:
        return dict(self.effects[operation]) if operation in self.effects else None

    def list_unverified_guard_effects(self) -> list[JsonDict]:
        return [dict(r) for r in sorted(self.effects.values(), key=lambda item: str(item.get("created_at", ""))) if r.get("state") != "verified"]

    def insert_guard_effect(self, *, operation: str, campaign: str, created_at: str, state: str, raw: str, thread: str | None = None, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None:
        if operation in self.effects:
            raise PgStateStoreError(f"duplicate_guard_effect:{operation}")
        self.effects[operation] = {"operation": operation, "campaign": campaign, "created_at": normalize_iso(created_at), "state": state, "raw": raw, "thread": thread, "gmail_id": gmail_id, "checks_json": dict(checks) if checks is not None else None}

    def update_guard_effect(self, operation: str, *, state: str, gmail_id: str | None = None, checks: Mapping[str, object] | None = None) -> None:
        row = self.effects.get(operation)
        if row is not None:
            row["state"] = state
            if gmail_id is not None:
                row["gmail_id"] = gmail_id
            if checks is not None:
                row["checks_json"] = dict(checks)

    def get_sender_metadata(self, message_id: str) -> JsonDict | None:
        return dict(self.sender_metadata[message_id]) if message_id in self.sender_metadata else None

    def put_sender_metadata(self, message_id: str, payload: Mapping[str, object]) -> None:
        self.sender_metadata[message_id] = dict(payload)

    def get_campaign_record(self, record_id: str) -> JsonDict | None:
        return dict(self.campaign_records[record_id]) if record_id in self.campaign_records else None

    def list_campaign_records(self, *, campaign: str | None = None, record_kind: str | None = None, state: str | None = None) -> list[JsonDict]:
        rows: list[JsonDict] = []
        for row in self.campaign_records.values():
            payload = row.get("payload_json")
            if (campaign is not None and row.get("campaign") != campaign) or (state is not None and row.get("state") != state):
                continue
            if record_kind is not None and (not isinstance(payload, dict) or payload.get("kind") != record_kind):
                continue
            rows.append(dict(row))
        rows.sort(key=lambda item: (str(item.get("updated_at", "")), str(item.get("id", ""))))
        return rows

    def upsert_campaign_record(self, *, record_id: str, campaign: str, state: str, payload: Mapping[str, object], recipient_email: str | None = None, recipient_sha256: str | None = None, updated_at: str | None = None) -> None:
        self.campaign_records[record_id] = {"id": record_id, "campaign": campaign, "recipient_sha256": _recipient_hash(recipient_email, recipient_sha256), "state": state, "payload_json": dict(payload), "updated_at": normalize_iso(updated_at) if updated_at else now_iso()}

    def delete_campaign_record(self, record_id: str) -> bool:
        return self.campaign_records.pop(record_id, None) is not None

    def upsert_runtime_report(self, *, capability_id: str, status: str, ok: bool, generated_at: str, report: Mapping[str, object]) -> None:
        self.runtime_reports[capability_id] = {"capability_id": capability_id, "status": status, "ok": bool(ok), "generated_at": normalize_iso(generated_at), "report_json": dict(report)}

    def get_runtime_report(self, capability_id: str) -> JsonDict | None:
        return dict(self.runtime_reports[capability_id]) if capability_id in self.runtime_reports else None

    def load_recent_dedupe_keys(self, cutoff_unix: float) -> dict[str, float]:
        return {k: float(r["ts_unix"]) for k, r in self.dedupe_events.items() if isinstance(r.get("ts_unix"), (int, float)) and float(r["ts_unix"]) >= cutoff_unix}

    def upsert_dedupe_event(self, *, event_key: str, trigger_type: str, legacy_id: str, status: str, workflow_id: str | None, ts_unix: float) -> None:
        existing = self.dedupe_events.get(event_key)
        resolved_wf = workflow_id if workflow_id is not None else (existing.get("workflow_id") if existing else None)
        self.dedupe_events[event_key] = {"event_key": event_key, "trigger_type": trigger_type, "legacy_id": legacy_id, "status": status, "workflow_id": resolved_wf, "ts_unix": float(ts_unix)}

    def enqueue_streamhouse_event(self, *, stream: str, event_type: str, subject_id: str, dedupe_key: str, scope_key: str, entity_key: str, sanitized_payload: Mapping[str, object]) -> JsonDict:
        event_id, clean_dedupe, _, payload_sha, safe_payload = _build_outbox_record(stream, event_type, subject_id, dedupe_key, scope_key, entity_key, sanitized_payload)
        if clean_dedupe not in self.outbox_events:
            self.outbox_events[clean_dedupe] = {"event_id": event_id, "stream": stream.strip()[:120], "event_type": event_type.strip()[:120], "subject_id": subject_id.strip()[:160], "dedupe_key": clean_dedupe, "scope_key": scope_key.strip()[:120], "entity_key": entity_key.strip()[:120], "request_json": safe_payload, "payload_sha256": payload_sha, "status": "pending", "created_ts": time.time()}
        return {"eventId": event_id, "dedupeKey": clean_dedupe, "payloadSha256": payload_sha}


def open_state_store(*, database_url: str | None = None, ensure_schema: bool = True, allow_memory_mode: bool = True) -> PgStateStoreProtocol:
    """Ouvre le store PG19 ou ``InMemoryPgStateStore`` si ``RBW_STATE_STORE_MODE=memory``."""
    if allow_memory_mode and os.getenv("RBW_STATE_STORE_MODE", "").strip().lower() == "memory":
        return InMemoryPgStateStore()
    url = database_url if database_url is not None else env_first("RBW_CORE_DATABASE_URL", "ORION_DATABASE_URL")
    if not url:
        raise PgStateStoreError("database_url_missing: RBW_CORE_DATABASE_URL/ORION_DATABASE_URL requis")
    store = PgStateStore(url)
    if ensure_schema:
        store.ensure_schema()
    return store


def load_legacy_sqlite_rows_readonly(sqlite_path: Path, query: str, params: Sequence[object] = ()) -> list[JsonDict]:
    """Import lecture seule explicite depuis SQLite legacy (``RBW_LEGACY_SQLITE_READ_IMPORT=1``)."""
    if not legacy_sqlite_read_import_enabled():
        raise PgStateStoreError("legacy_sqlite_read_import_disabled")
    if not sqlite_path.exists():
        return []
    loader = importlib.import_module("sqlite3")
    connect_fn = getattr(loader, "connect", None)
    row_cls = getattr(loader, "Row", None)
    if not callable(connect_fn):
        raise PgStateStoreError("sqlite_module_unavailable")
    conn = connect_fn(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        if row_cls is not None:
            conn.row_factory = row_cls
        rows = conn.execute(query, tuple(params)).fetchall()
        out: list[JsonDict] = []
        for row in rows:
            keys_fn = getattr(row, "keys", None)
            if callable(keys_fn):
                row_keys = keys_fn()
                out.append({str(k): row[k] for k in row_keys})
        return out
    finally:
        conn.close()
