"""Pont d'événements NATS -> Temporal avec déduplication persistée en PG19."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from temporalio.client import Client

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.rbw_pg_state_store import (
    PgStateStoreError,
    PgStateStoreProtocol,
    legacy_json_mirror_enabled,
    open_state_store,
)

try:
    from nats.aio.client import Client as NatsClient
except ImportError:
    NatsClient = None


EVENT_MANIFEST = Path("/srv/rbw-agents-oss/config/temporal/event-triggers.json")
DEDUPE_LEDGER = Path("/srv/rbw-agents-oss/logs/event-bridge-dedupe.jsonl")
SUBJECT_MAP = {
    "FlagChange": "rbw.flag_change",
    "SessionEnd": "rbw.session_end",
}

DEDUPE_TTL_SECONDS = int(os.getenv("RBW_EVENT_DEDUPE_TTL_SECONDS", "21600"))
MAX_IN_MEMORY_KEYS = int(os.getenv("RBW_EVENT_DEDUPE_MAX_KEYS", "10000"))


class _NatsMsgProtocol(Protocol):
    data: bytes


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_event_key(trigger_type: str, legacy_id: str, event: Mapping[str, object]) -> str:
    payload = {
        "trigger_type": trigger_type,
        "legacy_id": legacy_id,
        "event": dict(event),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _try_open_store() -> PgStateStoreProtocol | None:
    try:
        return open_state_store(allow_memory_mode=True)
    except (PgStateStoreError, OSError):
        return None


def _load_recent_dedupe_keys(*, store: PgStateStoreProtocol | None = None) -> dict[str, float]:
    cutoff = time.time() - DEDUPE_TTL_SECONDS
    target_store = store
    owns_store = False
    if target_store is None:
        target_store = _try_open_store()
        owns_store = target_store is not None
    if target_store is not None:
        try:
            return target_store.load_recent_dedupe_keys(cutoff)
        finally:
            if owns_store:
                target_store.close()

    if not legacy_json_mirror_enabled() or not DEDUPE_LEDGER.exists():
        return {}

    keys: dict[str, float] = {}
    try:
        for line in DEDUPE_LEDGER.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            key = row.get("event_key")
            ts = row.get("ts_unix")
            if not isinstance(key, str) or not isinstance(ts, (int, float)):
                continue
            tsf = float(ts)
            if tsf >= cutoff:
                keys[key] = tsf
    except OSError as exc:
        print(f"[event-bridge] failed loading dedupe ledger: {exc}", flush=True)
    return keys


def _append_dedupe_ledger(
    event_key: str,
    trigger_type: str,
    legacy_id: str,
    status: str,
    workflow_id: str | None,
    *,
    store: PgStateStoreProtocol | None = None,
    ts_unix: float | None = None,
) -> None:
    ts_val = time.time() if ts_unix is None else float(ts_unix)
    target_store = store
    owns_store = False
    if target_store is None:
        target_store = _try_open_store()
        owns_store = target_store is not None
    if target_store is not None:
        try:
            target_store.upsert_dedupe_event(
                event_key=event_key,
                trigger_type=trigger_type,
                legacy_id=legacy_id,
                status=status,
                workflow_id=workflow_id,
                ts_unix=ts_val,
            )
        finally:
            if owns_store:
                target_store.close()

    if legacy_json_mirror_enabled():
        DEDUPE_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": _now_iso(),
            "ts_unix": ts_val,
            "event_key": event_key,
            "trigger_type": trigger_type,
            "legacy_id": legacy_id,
            "status": status,
            "workflow_id": workflow_id,
        }
        with DEDUPE_LEDGER.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _prune_in_memory(keys: dict[str, float]) -> None:
    if len(keys) <= MAX_IN_MEMORY_KEYS:
        return
    newest = sorted(keys.items(), key=lambda kv: kv[1], reverse=True)[:MAX_IN_MEMORY_KEYS]
    keys.clear()
    keys.update(dict(newest))


def _is_recent_duplicate(keys: Mapping[str, float], event_key: str) -> bool:
    ts = keys.get(event_key)
    if ts is None:
        return False
    return (time.time() - ts) <= DEDUPE_TTL_SECONDS


async def main() -> None:
    if NatsClient is None:
        raise RuntimeError("nats-py not installed. pip install nats-py")

    raw_mapping = json.loads(EVENT_MANIFEST.read_text(encoding="utf-8"))
    mapping = raw_mapping.get("triggers", []) if isinstance(raw_mapping, dict) else []
    by_trigger: dict[str, list[dict[str, object]]] = {}
    for row in mapping:
        if not isinstance(row, dict) or not row.get("enabled", True):
            continue
        by_trigger.setdefault(str(row["triggerType"]), []).append(row)

    store = _try_open_store()
    dedupe_keys = _load_recent_dedupe_keys(store=store)
    print(f"[event-bridge] loaded {len(dedupe_keys)} recent dedupe keys (pg={'on' if store is not None else 'off'})", flush=True)

    temporal = await Client.connect("127.0.0.1:57233")
    nc = NatsClient()
    await nc.connect(
        servers=["nats://127.0.0.1:14222"],
        name="rbw-event-bridge",
        reconnect_time_wait=2,
        max_reconnect_attempts=-1,
    )

    async def mk_handler(trigger_type: str) -> Callable[[_NatsMsgProtocol], Awaitable[None]]:
        async def handler(msg: _NatsMsgProtocol) -> None:
            try:
                decoded = json.loads(msg.data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                print(f"[event-bridge] invalid JSON for {trigger_type}: {exc}", flush=True)
                return
            if not isinstance(decoded, dict):
                return

            rows = by_trigger.get(trigger_type, [])
            if not rows:
                return

            for row in rows:
                legacy_id = str(row.get("legacy_id") or "<unknown>")
                workflow_base = str(row.get("workflow_id") or f"rbw.{legacy_id}")
                try:
                    event_key = _canonical_event_key(trigger_type, legacy_id, decoded)
                    if _is_recent_duplicate(dedupe_keys, event_key):
                        print(f"[event-bridge] skipped duplicate trigger_type={trigger_type} legacy_id={legacy_id} key={event_key[:12]}", flush=True)
                        continue
                    workflow_id = f"{workflow_base}-{event_key[:12]}"
                    payload = {"legacy_id": legacy_id, "name": row.get("name"), "event": decoded}
                    try:
                        await temporal.start_workflow(
                            "RbwAutomationWorkflow",
                            payload,
                            id=workflow_id,
                            task_queue=str(row.get("task_queue", "default")),
                        )
                        ts_now = time.time()
                        dedupe_keys[event_key] = ts_now
                        _append_dedupe_ledger(event_key, trigger_type, legacy_id, "started", workflow_id, store=store, ts_unix=ts_now)
                        print(f"triggered {workflow_id} from {trigger_type} key={event_key[:12]}", flush=True)
                    except Exception as exc:
                        msg_text = str(exc).lower()
                        if "already" in msg_text and "workflow" in msg_text:
                            ts_now = time.time()
                            dedupe_keys[event_key] = ts_now
                            _append_dedupe_ledger(event_key, trigger_type, legacy_id, "already_started", workflow_id, store=store, ts_unix=ts_now)
                            print(f"[event-bridge] duplicate already started workflow_id={workflow_id}", flush=True)
                        else:
                            print(f"[event-bridge] trigger failed trigger_type={trigger_type} legacy_id={legacy_id} err={exc}", flush=True)
                except Exception as exc:
                    print(f"[event-bridge] handler error trigger_type={trigger_type} legacy_id={legacy_id} err={exc}", flush=True)

            _prune_in_memory(dedupe_keys)

        return handler

    for trigger_type, subject in SUBJECT_MAP.items():
        await nc.subscribe(subject, cb=await mk_handler(trigger_type))
        print(f"subscribed: {subject} ({trigger_type})", flush=True)

    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
