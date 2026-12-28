"""Pont runtime-v2 avec persistance PG19 (``orion.oss_runtime_reports`` + outbox Streamhouse)."""

from __future__ import annotations

import fcntl
import json
import sys
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path("/srv/rbw-agents-oss")
PACKAGES = ROOT / "packages"
if str(PACKAGES) not in sys.path:
    sys.path.insert(0, str(PACKAGES))
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from lib.rbw_pg_state_store import (
    PgStateStoreError,
    PgStateStoreProtocol,
    legacy_json_mirror_enabled,
    open_state_store,
)
from rbw_agent_runtime.catalog import CatalogRepository
from rbw_agent_runtime.execution import execute_argv
from rbw_agent_runtime.policy import PolicyEngine
from rbw_agent_runtime.telemetry import append_event, runtime_attributes

_REPOSITORY = CatalogRepository(ROOT)
_POLICY = PolicyEngine()
_TELEMETRY = ROOT / "logs" / "runtime-v2-events.jsonl"
_OPS = Path("/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops")
_RUNTIME_REPORTS = _OPS / "runtime-v2"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def runtime_report_path(legacy_id: str) -> Path:
    safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in legacy_id).strip("-")
    return _RUNTIME_REPORTS / f"{safe_id or 'unknown'}-last.json"


def _try_open_store() -> PgStateStoreProtocol | None:
    try:
        return open_state_store(allow_memory_mode=True)
    except (PgStateStoreError, OSError):
        return None


def _write_runtime_report(
    decision: Mapping[str, object],
    result: Mapping[str, object],
    *,
    stage: str,
    store: PgStateStoreProtocol | None = None,
) -> dict[str, object]:
    legacy_id = str(decision.get("legacy_id") or "unknown")
    report_path = runtime_report_path(legacy_id)
    history_path = report_path.with_name(report_path.name.replace("-last.json", "-history.jsonl"))
    generated_at = _now_iso()
    ok = result.get("ok") is True
    timeout = bool(result.get("timeout"))
    business_failure = bool(result.get("businessFailure"))
    if ok:
        status = "passed"
    elif timeout:
        status = "timeout"
    elif business_failure:
        status = "business_failed"
    elif stage == "preflight":
        status = "blocked"
    else:
        status = "technical_failed"
    technical_reason = str(result.get("errorType") or result.get("error") or "nonzero_exit")
    env_obj = decision.get("env")
    env_keys = sorted(str(k) for k in env_obj) if isinstance(env_obj, Mapping) else []
    counts: dict[str, int] = {
        "runs": 1,
        "exitCode": int(str(result.get("exitCode") or 0)),
        "timeouts": int(timeout),
        "businessFailures": int(business_failure),
        "technicalFailures": int(not ok and not timeout and not business_failure),
        "stdoutBytes": int(str(result.get("stdoutBytes") or 0)),
        "stderrBytes": int(str(result.get("stderrBytes") or 0)),
    }
    report: dict[str, object] = {
        "generatedAt": generated_at,
        "contractVersion": "runtime-v2-execution-report-v1",
        "capabilityId": legacy_id,
        "ok": ok,
        "status": status,
        "summary": f"runtime_v2_execution: id={legacy_id} stage={stage} backend={decision.get('backend')} status={status} exitCode={result.get('exitCode')}",
        "counts": counts,
        "blockingReasons": [] if ok or business_failure else [technical_reason],
        "warningReasons": ["business_result_non_ok"] if business_failure else [],
        "artifacts": {"pgTable": "orion.oss_runtime_reports", "reportJson": str(report_path) if legacy_json_mirror_enabled() else None},
        "checks": {
            "stage": stage,
            "executionBackend": decision.get("backend"),
            "policyMode": decision.get("policy_mode"),
            "policyDecision": decision.get("decision"),
            "specHash": decision.get("spec_hash"),
            "manifestEnvKeys": env_keys,
            "timeout": timeout,
            "businessFailure": business_failure,
            "durationSeconds": result.get("durationSeconds"),
        },
        "data": {},
        "updatedBy": "runtime-v2-bridge",
    }

    target_store = store
    owns_store = False
    if target_store is None:
        target_store = _try_open_store()
        owns_store = target_store is not None
    if target_store is not None:
        try:
            target_store.upsert_runtime_report(
                capability_id=legacy_id,
                status=status,
                ok=ok,
                generated_at=generated_at,
                report=report,
            )
            target_store.enqueue_streamhouse_event(
                stream="oss_runtime_reports",
                event_type=f"runtime_v2.{stage}.{status}",
                subject_id=legacy_id,
                dedupe_key=f"rtv2:{legacy_id}:{stage}:{generated_at}:{uuid.uuid4().hex[:8]}",
                scope_key="service:rbw-agents-oss",
                entity_key=f"capability:{legacy_id}",
                sanitized_payload={
                    "capabilityId": legacy_id,
                    "stage": stage,
                    "ok": ok,
                    "status": status,
                    "generatedAt": generated_at,
                    "counts": counts,
                    "backend": decision.get("backend"),
                },
            )
        finally:
            if owns_store:
                target_store.close()

    if legacy_json_mirror_enabled():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_name(f".{report_path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        json.loads(tmp.read_text(encoding="utf-8"))
        tmp.replace(report_path)
        line = json.dumps({"ts": generated_at, "capabilityId": legacy_id, "ok": ok, "status": status, "counts": counts}, ensure_ascii=False) + "\n"
        with history_path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write(line)
            handle.flush()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return report


def load_manifest_entries() -> dict[str, dict[str, object]]:
    """Return an mtime-cached, duplicate-checked manifest index."""
    return _REPOSITORY.manifest_entries()


def preflight_invocation(
    payload: Mapping[str, object],
    entry: Mapping[str, object] | None,
    *,
    store: PgStateStoreProtocol | None = None,
) -> dict[str, object]:
    legacy_id = payload.get("legacy_id")
    spec = _REPOSITORY.spec(str(legacy_id)) if legacy_id else None
    decision = _POLICY.evaluate(dict(payload), dict(entry) if entry is not None else None, spec, spec_hash=_REPOSITORY.spec_hash(str(legacy_id)) if legacy_id else None)
    data: dict[str, object] = decision.model_dump(mode="json")
    append_event(
        _TELEMETRY,
        "rbw.agent.preflight",
        runtime_attributes(
            legacy_id=str(data.get("legacy_id")) if data.get("legacy_id") is not None else None,
            backend=str(data.get("backend")) if data.get("backend") is not None else None,
            policy_mode=str(data.get("policy_mode") or "shadow"),
            decision=str(data.get("decision") or "block"),
            risk_class=str(data.get("risk_class")) if data.get("risk_class") is not None else None,
        ),
        store=store,
        strictReasons=data.get("strict_reasons", []),
        shadowReasons=data.get("shadow_reasons", []),
        specHash=data.get("spec_hash"),
        cache=_REPOSITORY.cache_state(),
    )
    if not data.get("allowed") and data.get("legacy_id"):
        strict_reasons = data.get("strict_reasons")
        reason_list = [str(r) for r in strict_reasons] if isinstance(strict_reasons, list) else ["preflight_blocked"]
        _write_runtime_report(
            data,
            {
                "ok": False,
                "exitCode": 2,
                "timeout": False,
                "businessFailure": False,
                "errorType": "RuntimeV2PreflightBlocked",
                "error": ",".join(reason_list),
                "durationSeconds": 0.0,
            },
            stage="preflight",
            store=store,
        )
    return data


def run_structured_invocation(
    decision: Mapping[str, object],
    extra_env: Mapping[str, object] | None = None,
    *,
    store: PgStateStoreProtocol | None = None,
) -> dict[str, object]:
    try:
        result: dict[str, object] = execute_argv(dict(decision), extra_env=dict(extra_env) if extra_env is not None else None)
    except Exception as exc:
        result = {
            "ok": False,
            "exitCode": 127,
            "timeout": False,
            "businessFailure": False,
            "durationSeconds": 0.0,
            "stdout": "",
            "stderr": "",
            "stdoutPreview": "",
            "stderrPreview": str(exc)[:1600],
            "stdoutBytes": 0,
            "stderrBytes": len(str(exc).encode("utf-8", errors="ignore")),
            "stdoutTruncated": False,
            "stderrTruncated": False,
            "jsonStatus": {},
            "executionBackend": "argv",
            "errorType": exc.__class__.__name__,
            "error": str(exc),
        }
    _write_runtime_report(decision, result, stage="execution", store=store)
    append_event(
        _TELEMETRY,
        "rbw.agent.execution.completed",
        runtime_attributes(
            legacy_id=str(decision.get("legacy_id")) if decision.get("legacy_id") is not None else None,
            backend="argv",
            policy_mode=str(decision.get("policy_mode") or "shadow"),
            decision=str(decision.get("decision") or "allow"),
            risk_class=str(decision.get("risk_class")) if decision.get("risk_class") is not None else None,
        ),
        store=store,
        ok=result.get("ok"),
        exitCode=result.get("exitCode"),
        timeout=result.get("timeout"),
        durationSeconds=result.get("durationSeconds"),
        stdoutBytes=result.get("stdoutBytes"),
        stderrBytes=result.get("stderrBytes"),
    )
    return result
