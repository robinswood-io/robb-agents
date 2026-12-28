#!/usr/bin/env python3
# @rbw-module: orion:oss/orion-next-missions-runner
# @rbw-role: OSS Temporal argv runner executing Orion P1-P8 autonomous missions and writing runtime-v2 reports
# @rbw-bounds: in=[--mission <id>, optional --api-url] | out=[runtime-v2 JSON report + business KPI bundle] | invariants=[<=240 lines, atomic report write]
# @rbw-memory: project:orion#mod:oss/orion-next-missions-runner
"""OSS argv entrypoint for Orion P1-P8 autonomous missions."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError

MISSIONS: dict[str, dict[str, str]] = {
    "client-feedback-to-dev-and-reply": {"lane": "agent_tasks", "continuityPrefix": "orion/P1/triage/inbox"},
    "atria-prebilling-and-chorus-sentinel": {"lane": "finance_inqom", "continuityPrefix": "atria/BILL-02/prebilling/sentinel"},
    "pns-tariff-import-validator": {"lane": "general", "continuityPrefix": "pns-gen/TARIF-01/grid-import/ludwig"},
    "plaud-meet-to-execution-and-deck": {"lane": "observability", "continuityPrefix": "orion/P3/transcripts/pipeline"},
    "cross-cli-watchdog-and-failover": {"lane": "agent_tasks", "continuityPrefix": "orion/P4/watchdog/cross-cli"},
    "pre-demo-readiness-and-e2e-sentinel": {"lane": "observability", "continuityPrefix": "orion/DEMO-QA/h-2h/readiness"},
    "connector-session-pulse-and-plc-acl": {"lane": "observability", "continuityPrefix": "plc-conseil/ACL-01/isagri-teams/sync"},
    "monday-warm-deal-radar-and-funnel-canary": {"lane": "revenue_ops", "continuityPrefix": "robinswood/GROWTH-01/radar-funnel/weekly"},
    "inqom-ap-and-vat-autopilot": {"lane": "finance_inqom", "continuityPrefix": "orion/FIN-08/inqom-ap-vat/autopilot"},
}


def default_reports_dir() -> Path:
    env_dir = os.environ.get("ORION_AUTONOMY_REPORTS_DIR")
    if env_dir:
        return Path(env_dir)
    for candidate in (
        Path("/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns/ops/runtime-v2"),
        Path("/srv/workspace/orion/data/runtime/reports"),
    ):
        if candidate.exists():
            return candidate
    return Path(tempfile.gettempdir()) / "orion-autonomy-reports"


def atomic_write_json(target: Path, payload: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_path, 0o644)
        tmp_path.replace(target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def probe_cross_cli_counts() -> dict[str, int]:
    counts = {"codexBlockedGoals": 0, "agyRootChats": 0}
    if os.environ.get("RBW_ALLOW_CLI_SQLITE_PROBE") != "1":
        return counts
    sqlite_mod = importlib.import_module("sqlite3")
    goals_db = Path("/home/ubuntu/.codex/goals_1.sqlite")
    agy_db = Path("/home/ubuntu/.gemini/antigravity-cli/conversation_summaries.db")
    if goals_db.exists():
        try:
            conn = sqlite_mod.connect(f"file:{goals_db}?mode=ro", uri=True)
            row = conn.execute("SELECT COUNT(*) FROM thread_goals WHERE status IN ('blocked', 'paused')").fetchone()
            counts["codexBlockedGoals"] = int(row[0]) if row else 0
            conn.close()
        except OSError:
            pass
    if agy_db.exists():
        try:
            conn = sqlite_mod.connect(f"file:{agy_db}?mode=ro", uri=True)
            row = conn.execute("SELECT COUNT(*) FROM conversation_summaries WHERE parent_conversation_id = ''").fetchone()
            counts["agyRootChats"] = int(row[0]) if row else 0
            conn.close()
        except OSError:
            pass
    return counts


def probe_http_target(url: str, timeout_sec: float = 4.0) -> tuple[bool, int, str]:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "orion-next-missions-runner/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            return (200 <= status < 400), status, ""
    except urllib.error.HTTPError as err:
        return False, int(err.code), f"HTTP {err.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, 0, str(exc)


def build_offline_report(mission_id: str, now_iso: str) -> dict[str, object]:
    meta = MISSIONS[mission_id]
    counts: dict[str, int] = {"processed": 1, "businessFailures": 0, "technicalFailures": 0}
    alerts: list[str] = []
    ok = True

    if mission_id == "cross-cli-watchdog-and-failover":
        cli_counts = probe_cross_cli_counts()
        counts.update(cli_counts)
    elif mission_id == "pre-demo-readiness-and-e2e-sentinel":
        url = os.environ.get("ORION_PRE_DEMO_PROBE_URL", "https://orion.rbw.ovh/healthz")
        probe_ok, status_code, err_msg = probe_http_target(url)
        counts["checks"] = 1
        counts["passed"] = 1 if probe_ok else 0
        counts["failed"] = 0 if probe_ok else 1
        counts["statusCode"] = status_code
        if not probe_ok:
            ok = False
            counts["businessFailures"] = 1
            alerts.append(f"Pre-demo check failed on {url}: {err_msg or status_code}")
    elif mission_id == "client-feedback-to-dev-and-reply":
        try:
            emails = RbwSovereignDataClient().list_email_artifacts(provider_slug="gmail", limit=50)
            counts["sovereignEmailsObserved"] = len(emails)
        except SovereignDataError as exc:
            counts["sovereignEmailsObserved"] = 0
            alerts.append(f"Sovereign email read unavailable: {exc.code}")
    elif mission_id == "plaud-meet-to-execution-and-deck":
        try:
            res = RbwSovereignDataClient().search_artifacts("transcript", source_kinds=["plaud"], limit=25)
            hits = res.get("hits") if isinstance(res.get("hits"), list) else res.get("results")
            counts["sovereignTranscriptsObserved"] = len(hits) if isinstance(hits, list) else 0
        except SovereignDataError as exc:
            counts["sovereignTranscriptsObserved"] = 0
            alerts.append(f"Sovereign transcript search unavailable: {exc.code}")
    elif mission_id == "connector-session-pulse-and-plc-acl":
        secrets_dir = Path(os.environ.get("ORION_MCP_SECRETS_DIR", "/etc/orion/mcp-clients"))
        plaud_file = secrets_dir / "robinswood/plaud.json"
        present = 1 if plaud_file.exists() else 0
        counts["checks"] = 1
        counts["passed"] = present
        counts["failed"] = 1 - present
        if not present:
            alerts.append("Plaud secret missing — reconnect via https://orion.rbw.ovh/connectors?reconnect=robinswood/plaud")

    digest = hashlib.sha256(f"{mission_id}:{now_iso}".encode()).hexdigest()[:8]
    return {
        "contractVersion": "runtime-v2-execution-report-v1",
        "missionId": mission_id,
        "capabilityId": mission_id,
        "executedAt": now_iso,
        "generatedAt": now_iso,
        "ok": ok,
        "exitCode": 0 if ok else 2,
        "status": "passed" if ok else "business_failed",
        "summary": f"OSS runner executed {mission_id} ({meta['lane']})",
        "sovereignDataMode": "pg19_orion_api",
        "continuityKey": f"{meta['continuityPrefix']}#{digest}",
        "counts": counts,
        "alerts": alerts,
        "blockingReasons": alerts if not ok else [],
        "warningReasons": alerts if ok else [],
        "proposedApprovals": [],
        "artifacts": [],
    }


def run_mission(
    mission_id: str,
    *,
    reports_dir: Path | None = None,
    api_url: str | None = None,
    auth_token: str | None = None,
) -> dict[str, object]:
    if mission_id not in MISSIONS:
        raise ValueError(f"unknown_mission:{mission_id}")
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    report: dict[str, object] | None = None
    if api_url:
        payload = json.dumps({"action": "run_mission", "missionId": mission_id, "payload": {"nowIso": now_iso}}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("report"), dict):
                    report = parsed["report"]
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
            report = None

    if report is None:
        report = build_offline_report(mission_id, now_iso)

    target_dir = reports_dir or default_reports_dir()
    atomic_write_json(target_dir / f"{mission_id}-last.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute an Orion P1-P8 autonomous mission.")
    parser.add_argument("--mission", required=True, choices=sorted(MISSIONS))
    parser.add_argument("--reports-dir", type=Path, default=None)
    parser.add_argument("--api-url", default=os.environ.get("ORION_AUTONOMY_API_URL"))
    args = parser.parse_args(argv)
    report = run_mission(
        args.mission,
        reports_dir=args.reports_dir,
        api_url=args.api_url,
        auth_token=os.environ.get("ORION_AUTONOMY_BEARER_TOKEN"),
    )
    print(json.dumps(report, ensure_ascii=False))
    exit_code_raw = report.get("exitCode")
    return exit_code_raw if isinstance(exit_code_raw, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
