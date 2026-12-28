#!/usr/bin/env python3
"""Guard invariants for OSS inbound mail autonomy.

This wrapper is intentionally strict after triage/sync:
- actionable replies captured in response-log must have a Sellsy sync state entry;
- triage/sync reports must be healthy and fresh;
- alerting must not silently miss newly persisted replies.

On critical regressions it sends a deduplicated Listmonk alert and exits non-zero so
Temporal/wrapper failure monitoring also catches the problem.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from listmonk_notify import send_listmonk_notification
except Exception:  # pragma: no cover - guard must still write reports if alert helper is broken
    send_listmonk_notification = None  # type: ignore

CAMPAIGNS = Path('/home/craft/.craft-agent/workspaces/my-workspace-2/campaigns')
OPS = CAMPAIGNS / 'ops'
TRIAGE_REPORT = OPS / 'triage-emails-last.json'
SYNC_REPORT = OPS / 'inbound-email-sellsy-task-sync-last.json'
RESPONSE_LOG = CAMPAIGNS / 'response-log.json'
SYNC_STATE = OPS / 'inbound-email-sellsy-task-state.json'
GUARD_STATE = OPS / 'mail-autonomy-guard-state.json'
REPORT_JSON = OPS / 'mail-autonomy-guard-last.json'
REPORT_MD = OPS / 'mail-autonomy-guard-last.md'
REL_CONTEXT_PATH = Path('/srv/rbw-agents-oss/config/inbound-mail-relationships-context.json')
REL_SIGNALS_PATH = Path('/srv/rbw-agents-oss/state/inbound-mail-relationship-signals.json')

MAX_TRIAGE_AGE_MIN = int(os.environ.get('MAIL_GUARD_MAX_TRIAGE_AGE_MIN', '1440'))
MAX_SYNC_AGE_MIN = int(os.environ.get('MAIL_GUARD_MAX_SYNC_AGE_MIN', '1440'))
MAX_PENDING = int(os.environ.get('MAIL_GUARD_MAX_PENDING', '0'))
ALERT_RECIPIENT = os.environ.get('MAIL_GUARD_ALERT_TO', 'thibault@robinswood.io')


def now() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now().isoformat().replace('+00:00', 'Z')


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except Exception as exc:
        return {'__load_error__': str(exc), '__path__': str(path)}


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def age_minutes(value: Any) -> float | None:
    dt = parse_dt(value)
    if not dt:
        return None
    return (now() - dt).total_seconds() / 60.0


def row_id(row: dict[str, Any]) -> str:
    return str(row.get('gmailMessageId') or row.get('id') or '').strip()


def issue(code: str, severity: str, message: str, **extra: Any) -> dict[str, Any]:
    out = {'code': code, 'severity': severity, 'message': message}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def build_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Mail Autonomy Guard — {report['generatedAt']}",
        '',
        f"- OK: {report['ok']}",
        f"- Status: {report['status']}",
        f"- Summary: {report['summary']}",
        '',
        '## Counts',
    ]
    for k, v in (report.get('counts') or {}).items():
        lines.append(f"- {k}: {v}")
    lines.extend(['', '## Issues'])
    issues = report.get('issues') or []
    if not issues:
        lines.append('- None')
    else:
        for it in issues:
            lines.append(f"- **{it.get('severity')} / {it.get('code')}** — {it.get('message')}")
            if it.get('sample'):
                lines.append(f"  - Sample: `{it.get('sample')}`")
    perf = report.get('performance') or {}
    if perf:
        lines.extend(['', '## Performance'])
        for k, v in perf.items():
            lines.append(f"- {k}: {v}")
    lines.extend(['', '## Artifacts'])
    for k, v in (report.get('artifacts') or {}).items():
        lines.append(f"- {k}: `{v}`")
    lines.append('')
    return '\n'.join(lines)


def send_guard_alert(report: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    critical = [x for x in report.get('issues') or [] if x.get('severity') == 'critical']
    if not critical:
        return {'ok': True, 'status': 'no_critical_issue', 'channel': 'none'}
    fingerprint_src = json.dumps(
        [{'code': x.get('code'), 'message': x.get('message'), 'sample': x.get('sample')} for x in critical],
        ensure_ascii=False,
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(fingerprint_src.encode()).hexdigest()[:16]
    if state.get('lastAlertFingerprint') == fingerprint:
        return {'ok': True, 'status': 'deduped', 'fingerprint': fingerprint, 'channel': 'none'}
    subject = f"OSS Mail Guard — régression critique ({len(critical)})"
    details = '\n'.join(f"- {x.get('code')}: {x.get('message')}" for x in critical)
    html_details = '<ul>' + ''.join(
        f"<li><strong>{html.escape(str(x.get('code')))}</strong>: {html.escape(str(x.get('message')))}</li>" for x in critical
    ) + '</ul>'
    if not send_listmonk_notification:
        return {'ok': False, 'channel': 'none', 'error': 'listmonk_helper_unavailable', 'fingerprint': fingerprint}
    result = send_listmonk_notification(
        subject=subject,
        title=subject,
        summary=report.get('summary') or 'Mail autonomy guard detected a critical regression.',
        details=details,
        details_html=html_details,
        template='alert',
        to_email=ALERT_RECIPIENT,
        component='mail-autonomy-guard',
        action_url='https://oss-agents.rbw.ovh',
        action_label='Ouvrir OSS Agents',
        secondary_action_url='https://mail.google.com/mail/u/0/#inbox',
        secondary_action_label='Ouvrir Gmail',
    )
    result['fingerprint'] = fingerprint
    if result.get('ok'):
        state['lastAlertFingerprint'] = fingerprint
        state['lastAlertAt'] = now_iso()
    return result


def main() -> int:
    started_at = now()
    triage = load_json(TRIAGE_REPORT, {})
    sync = load_json(SYNC_REPORT, {})
    response_log = load_json(RESPONSE_LOG, {})
    sync_state = load_json(SYNC_STATE, {})
    state = load_json(GUARD_STATE, {})
    issues: list[dict[str, Any]] = []

    for label, payload, path in [
        ('triage_report', triage, TRIAGE_REPORT),
        ('sync_report', sync, SYNC_REPORT),
        ('response_log', response_log, RESPONSE_LOG),
        ('sync_state', sync_state, SYNC_STATE),
    ]:
        if isinstance(payload, dict) and payload.get('__load_error__'):
            issues.append(issue('json_load_failed', 'critical', f"Cannot load {label}: {payload.get('__load_error__')}", path=str(path)))

    if triage and triage.get('ok') is False:
        issues.append(issue('triage_report_not_ok', 'critical', 'Latest triage report is not ok.', sample=triage.get('summary')))
    if sync and sync.get('ok') is False:
        issues.append(issue('sellsy_sync_report_not_ok', 'critical', 'Latest inbound Sellsy sync report is not ok.', sample=sync.get('summary')))

    triage_age = age_minutes(triage.get('generatedAt')) if isinstance(triage, dict) else None
    sync_age = age_minutes(sync.get('generatedAt')) if isinstance(sync, dict) else None
    if triage_age is None:
        issues.append(issue('triage_report_missing_time', 'critical', 'Latest triage report has no parseable generatedAt.'))
    elif triage_age > MAX_TRIAGE_AGE_MIN:
        issues.append(issue('triage_report_stale', 'critical', f"Latest triage report is stale: {triage_age:.0f} min old.", ageMinutes=round(triage_age, 1)))
    if sync_age is None:
        issues.append(issue('sync_report_missing_time', 'critical', 'Latest Sellsy sync report has no parseable generatedAt.'))
    elif sync_age > MAX_SYNC_AGE_MIN:
        issues.append(issue('sync_report_stale', 'critical', f"Latest Sellsy sync report is stale: {sync_age:.0f} min old.", ageMinutes=round(sync_age, 1)))

    rows = response_log.get('responses') if isinstance(response_log, dict) else []
    rows = rows if isinstance(rows, list) else []
    task_by_id = sync_state.get('taskByMessageId') if isinstance(sync_state, dict) else {}
    task_by_id = task_by_id if isinstance(task_by_id, dict) else {}
    ids = [row_id(r) for r in rows if isinstance(r, dict) and row_id(r)]
    unique_ids = set(ids)
    duplicate_count = max(0, len(ids) - len(unique_ids))
    if duplicate_count:
        issues.append(issue('response_log_duplicate_ids', 'critical', f"response-log contains {duplicate_count} duplicate Gmail message id(s)."))

    active_state_ids = {mid for mid in unique_ids if mid in task_by_id}
    stale_state_ids = sorted(set(task_by_id) - unique_ids)
    pending_rows = [r for r in rows if isinstance(r, dict) and row_id(r) and row_id(r) not in task_by_id]
    if len(pending_rows) > MAX_PENDING:
        sample = '; '.join(f"{row_id(r)} {r.get('subject', '')}" for r in pending_rows[:5])
        issues.append(issue('sellsy_sync_pending_backlog', 'critical', f"{len(pending_rows)} actionable replies are persisted but not synced/skipped in Sellsy state.", pending=len(pending_rows), sample=sample))

    sync_errors = sync.get('errors') if isinstance(sync, dict) else []
    if sync_errors:
        issues.append(issue('sellsy_sync_errors_present', 'critical', f"Latest Sellsy sync report contains {len(sync_errors)} error(s).", sample=json.dumps(sync_errors[:2], ensure_ascii=False)[:600]))
    sync_counts = sync.get('counts') if isinstance(sync, dict) else {}
    sync_report_pending = 0
    if isinstance(sync_counts, dict):
        try:
            sync_report_pending = int(sync_counts.get('pending') or 0)
        except Exception:
            sync_report_pending = 0
        if sync_report_pending > MAX_PENDING:
            if len(pending_rows) > MAX_PENDING:
                issues.append(issue('sellsy_sync_report_pending', 'critical', f"Latest Sellsy sync report still has pending={sync_report_pending}.", reportPending=sync_report_pending, authoritativePending=len(pending_rows)))
            else:
                issues.append(issue('sellsy_sync_report_pending_stale_snapshot', 'warning', f"Latest Sellsy sync report says pending={sync_report_pending}, but response-log + sync-state currently show pending={len(pending_rows)}.", reportPending=sync_report_pending, authoritativePending=len(pending_rows)))

    triage_counts = triage.get('counts') if isinstance(triage, dict) else {}
    if isinstance(triage_counts, dict):
        new_persisted = int(triage_counts.get('newPersistedReplies') or 0)
        alerts_sent = int(triage_counts.get('alertsSent') or 0)
        # Politique 0 email en journee : les alertes sont differees vers le Hub Orion et le rapport quotidien 08h00.
        hub_path = OPS / 'runtime-v2' / 'email-autonomy-hub-last.json'
        if new_persisted > 0 and not hub_path.exists():
            alert_res = triage.get('alertResult') if isinstance(triage, dict) else {}
            queued_ok = isinstance(alert_res, dict) and (alert_res.get('queued') is True or alert_res.get('channel') in {'listmonk', 'deferred_orion_hub'})
            if not queued_ok and alerts_sent < new_persisted:
                issues.append(issue('actionable_reply_deferred_gap', 'critical', f"Triage persisted {new_persisted} new replies with neither hub snapshot nor queued digest notification."))

    # Freshness checks for multi-channel relationship context & signals (Rule 52 anti-silence guard)
    if not REL_CONTEXT_PATH.exists():
        issues.append(issue('relationship_context_missing', 'warning', 'inbound-mail-relationships-context.json is missing.', path=str(REL_CONTEXT_PATH)))
    else:
        rel_ctx = load_json(REL_CONTEXT_PATH, {})
        if isinstance(rel_ctx, dict) and rel_ctx.get('__load_error__'):
            issues.append(issue('relationship_context_corrupt', 'critical', f"Cannot load relationship context: {rel_ctx.get('__load_error__')}", path=str(REL_CONTEXT_PATH)))
        else:
            rel_age = age_minutes(rel_ctx.get('generatedAt')) if isinstance(rel_ctx, dict) else None
            if rel_age is None:
                issues.append(issue('relationship_context_missing_time', 'warning', 'Relationship context has no parseable generatedAt.'))
            elif rel_age > 72 * 60:
                issues.append(issue('relationship_context_stale', 'critical', f"Relationship context is stale: {rel_age / 60:.1f}h old (>72h).", ageMinutes=round(rel_age, 1)))
            elif rel_age > 24 * 60:
                issues.append(issue('relationship_context_stale', 'warning', f"Relationship context is stale: {rel_age / 60:.1f}h old (>24h).", ageMinutes=round(rel_age, 1)))
    if not REL_SIGNALS_PATH.exists():
        issues.append(issue('relationship_signals_missing', 'warning', 'inbound-mail-relationship-signals.json is missing.', path=str(REL_SIGNALS_PATH)))
    else:
        rel_sig = load_json(REL_SIGNALS_PATH, {})
        if isinstance(rel_sig, dict) and rel_sig.get('__load_error__'):
            issues.append(issue('relationship_signals_corrupt', 'critical', f"Cannot load relationship signals: {rel_sig.get('__load_error__')}", path=str(REL_SIGNALS_PATH)))
        elif triage_age is not None and triage_age <= 120:
            sig_age = age_minutes(rel_sig.get('updatedAt')) if isinstance(rel_sig, dict) else None
            if sig_age is not None and sig_age > 24 * 60:
                issues.append(issue('relationship_signals_stale', 'warning', f"Relationship signals file is stale: {sig_age / 60:.1f}h old (>24h).", ageMinutes=round(sig_age, 1)))

    critical_count = sum(1 for x in issues if x.get('severity') == 'critical')
    elapsed_ms = max(0.1, round((now() - started_at).total_seconds() * 1000, 1))
    responses_per_second = round(len(rows) / (elapsed_ms / 1000.0), 2) if rows else 0
    report = {
        'generatedAt': now_iso(),
        'ok': critical_count == 0,
        'status': 'healthy' if critical_count == 0 else 'critical',
        'summary': f"mail_autonomy_guard: responses={len(rows)} activeSynced={len(active_state_ids)} historicalSynced={len(task_by_id)} stale={len(stale_state_ids)} pending={len(pending_rows)} issues={len(issues)} critical={critical_count}",
        'counts': {
            'responses': len(rows),
            'uniqueResponses': len(unique_ids),
            'activeSyncStateEntries': len(active_state_ids),
            'historicalSyncStateEntries': len(task_by_id),
            'staleSyncStateEntries': len(stale_state_ids),
            'pending': len(pending_rows),
            'syncReportPending': sync_report_pending,
            'duplicateResponseIds': duplicate_count,
            'issues': len(issues),
            'critical': critical_count,
        },
        'issues': issues,
        'performance': {
            'elapsedMs': elapsed_ms,
            'responsesPerSecond': responses_per_second,
            'syncStateEntries': len(task_by_id),
            'staleSyncStateEntries': len(stale_state_ids),
        },
        'artifacts': {
            'triageReport': str(TRIAGE_REPORT),
            'sellsySyncReport': str(SYNC_REPORT),
            'responseLog': str(RESPONSE_LOG),
            'sellsySyncState': str(SYNC_STATE),
            'guardReportJson': str(REPORT_JSON),
            'guardReportMd': str(REPORT_MD),
        },
    }
    alert_result = send_guard_alert(report, state)
    report['alertResult'] = alert_result
    state['lastRunAt'] = report['generatedAt']
    state['lastStatus'] = report['status']
    state['lastSummary'] = report['summary']
    if critical_count == 0:
        # A previous critical alert must not remain as active state once the guard is healthy.
        # Keep a resolved timestamp for auditability, but remove both dedupe fingerprint and
        # alert timestamp so downstream watchers cannot misread a stale alert as current.
        previous_fingerprint = state.pop('lastAlertFingerprint', None)
        previous_alert_at = state.pop('lastAlertAt', None)
        if previous_fingerprint or previous_alert_at:
            state['lastResolvedAt'] = report['generatedAt']
    write_json(GUARD_STATE, state)
    write_json(REPORT_JSON, report)
    REPORT_MD.write_text(build_markdown(report))
    print(json.dumps({'ok': report['ok'], 'status': report['status'], 'summary': report['summary'], 'counts': report['counts'], 'artifacts': report['artifacts']}, ensure_ascii=False))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
