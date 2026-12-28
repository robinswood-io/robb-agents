"""Télémétrie structurée souveraine (Streamhouse Outbox PG19 ; JSONL opt-in)."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


class _TelemetryStoreProtocol(Protocol):
    def enqueue_streamhouse_event(
        self,
        *,
        stream: str,
        event_type: str,
        subject_id: str,
        dedupe_key: str,
        scope_key: str,
        entity_key: str,
        sanitized_payload: Mapping[str, object],
    ) -> dict[str, object]: ...

    def close(self) -> None: ...


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def legacy_json_mirror_enabled() -> bool:
    return os.getenv("RBW_LEGACY_JSON_MIRROR", "0").strip() == "1"


def runtime_attributes(
    *,
    legacy_id: str | None,
    backend: str | None,
    policy_mode: str,
    decision: str,
    risk_class: str | None,
) -> dict[str, str | None]:
    """Return stable OpenTelemetry-compatible attributes without requiring an SDK import."""
    return {
        "service.name": "rbw-agents-oss",
        "service.version": "runtime-v2",
        "rbw.agent.id": legacy_id,
        "rbw.agent.execution.backend": backend,
        "rbw.agent.policy.mode": policy_mode,
        "rbw.agent.policy.decision": decision,
        "rbw.agent.risk.class": risk_class,
    }


def _try_open_telemetry_store() -> _TelemetryStoreProtocol | None:
    try:
        from lib.rbw_pg_state_store import PgStateStoreError, open_state_store

        return open_state_store(allow_memory_mode=True)
    except (ImportError, PgStateStoreError, OSError):
        return None


def append_event(
    path: Path,
    event: str,
    attributes: Mapping[str, object],
    *,
    store: _TelemetryStoreProtocol | None = None,
    **data: object,
) -> None:
    ts = now_iso()
    payload: dict[str, object] = {
        "ts": ts,
        "event": event,
        "attributes": dict(attributes),
        "data": dict(data),
    }
    target_store = store
    owns_store = False
    if target_store is None:
        target_store = _try_open_telemetry_store()
        owns_store = target_store is not None
    if target_store is not None:
        try:
            legacy_id = str(attributes.get("rbw.agent.id") or "unknown")
            dedupe_key = f"telemetry:{legacy_id}:{event}:{ts}:{uuid.uuid4().hex[:8]}"
            target_store.enqueue_streamhouse_event(
                stream="oss_runtime_telemetry",
                event_type=event,
                subject_id=legacy_id,
                dedupe_key=dedupe_key,
                scope_key="service:rbw-agents-oss",
                entity_key=f"agent:{legacy_id}",
                sanitized_payload=payload,
            )
        finally:
            if owns_store:
                target_store.close()

    if legacy_json_mirror_enabled():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
