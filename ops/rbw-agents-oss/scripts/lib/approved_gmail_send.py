from __future__ import annotations

import base64
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from email.header import Header
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from unicodedata import normalize as unicode_normalize
from zoneinfo import ZoneInfo

import requests

ROOT = Path('/srv/rbw-agents-oss')
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

GOOGLE_CREDS = Path('/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json')
GOOGLE_TOKENS = Path('/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json')
GMAIL_BASE = 'https://gmail.googleapis.com/gmail/v1'

HARD_LEGAL_MARKERS = {
    'mise en demeure', 'contentieux', 'precontentieux', 'précontentieux', 'litige',
    'tribunal', 'avocat', 'juridiction', 'clause attributive', 'production de pieces',
    'production de pièces', 'protocole transactionnel', 'transactionnel', 'settlement',
    'remboursement', 'refund demand', 'rubypayeur', 'recouvrement', 'preuve yousign',
    'pieces sous huit jours', 'pièces sous huit jours', 'amiens forum', 'assignation',
}
SOFT_LEGAL_FALSE_POSITIVE_TERMS = {'responsabilite', 'responsabilité'}
EMAIL_RE = re.compile(r'^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$')
BODY_STOP_RE = re.compile(r'^\s*(Ne pas ajouter|Après envoi|Apres envoi|Préflight|Preflight|---|\[Agent Intake|\[Agent Result)\b', re.I)
MONTHS_FR = {
    'janvier': 1, 'fevrier': 2, 'février': 2, 'mars': 3, 'avril': 4, 'mai': 5, 'juin': 6,
    'juillet': 7, 'aout': 8, 'août': 8, 'septembre': 9, 'octobre': 10, 'novembre': 11, 'decembre': 12, 'décembre': 12,
}

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default

def normalize_detection_text(value: str) -> str:
    text = unicode_normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode('ascii').lower()
    return re.sub(r'\s+', ' ', text).strip()

def _has_hard_legal_marker(norm_text: str) -> bool:
    return any(normalize_detection_text(marker) in norm_text for marker in HARD_LEGAL_MARKERS)

def is_operator_authorized_commercial_maintenance_notice(text: str) -> bool:
    norm = normalize_detection_text(text)
    if _has_hard_legal_marker(norm):
        return False
    return bool(
        'maintenance' in norm
        and ('non recondu' in norm or 'poursuite de la maintenance' in norm or 'date anniversaire' in norm)
        and ('envoyer uniquement via lapi gmail' in norm or 'envoyer via lapi gmail' in norm)
        and 'destinataire principal' in norm
        and 'sujet' in norm
        and 'corps' in norm
        and ('objectif : envoyer' in norm or 'objectif: envoyer' in norm or 'thibault a valide' in norm or 'explicitement demande' in norm)
    )

def is_soft_legal_false_positive(term: str, text: str) -> bool:
    term_norm = normalize_detection_text(term)
    return term_norm in SOFT_LEGAL_FALSE_POSITIVE_TERMS and is_operator_authorized_commercial_maintenance_notice(text)

def _extract_label_line(text: str, labels: list[str]) -> str:
    label_group = '|'.join(re.escape(label) for label in labels)
    rx = re.compile(rf'^\s*(?:{label_group})\s*:\s*(.+?)\s*$', re.I | re.M)
    m = rx.search(text or '')
    return m.group(1).strip() if m else ''

def _extract_body(text: str) -> str:
    lines = str(text or '').splitlines()
    start = None
    first_tail = ''
    for i, line in enumerate(lines):
        m = re.match(r'^\s*Corps\s*:\s*(.*)$', line, re.I)
        if m:
            start = i + 1
            first_tail = m.group(1).strip()
            break
    if start is None:
        return ''
    body_lines: list[str] = []
    if first_tail:
        body_lines.append(first_tail)
    for line in lines[start:]:
        if BODY_STOP_RE.match(line):
            break
        body_lines.append(line.rstrip())
    return '\n'.join(body_lines).strip()

def _split_recipients(value: str) -> list[str]:
    if not value:
        return []
    pairs = getaddresses([value.replace(';', ',')])
    emails: list[str] = []
    for _name, email in pairs:
        email = str(email or '').strip().lower()
        if email and email not in emails:
            emails.append(email)
    return emails

def _parse_not_before(norm_text: str) -> str | None:
    m = re.search(r'ne pas envoyer avant le\s+(\d{1,2})\s+([a-z]+)\s+(\d{4})', norm_text)
    if not m:
        return None
    day = int(m.group(1)); month = MONTHS_FR.get(m.group(2)); year = int(m.group(3))
    if not month:
        return None
    return f'{year:04d}-{month:02d}-{day:02d}'

def parse_approved_gmail_send_task(task: dict[str, Any]) -> dict[str, Any]:
    text = str(task.get('intent') or '')
    norm = normalize_detection_text(text)
    markers = (
        ('envoyer uniquement via lapi gmail' in norm or 'envoyer via lapi gmail' in norm)
        and 'destinataire principal' in norm
        and 'sujet' in norm
        and 'corps' in norm
    )
    if not markers:
        return {'matched': False}
    source = task.get('source') if isinstance(task.get('source'), dict) else {}
    blockers: list[str] = []
    if source.get('channel') != 'google-tasks':
        blockers.append('approved_gmail_send_requires_google_tasks_source')
    if str(source.get('taskListTitle') or '').strip() != 'RBW 👔':
        blockers.append('approved_gmail_send_requires_rbw_task_list')
    if _has_hard_legal_marker(norm):
        blockers.append('hard_legal_or_contentious_marker_present')
    if 'objectif : envoyer' not in norm and 'objectif: envoyer' not in norm:
        blockers.append('missing_explicit_send_objective')
    if not any(marker in norm for marker in ['absence de piece jointe', 'sans piece jointe', 'pieces jointes : aucune', 'aucune piece jointe']):
        blockers.append('missing_explicit_no_attachment_instruction')
    if 'ci joint' in norm or 'ci-joint' in norm:
        blockers.append('attachment_language_detected')
    to = _split_recipients(_extract_label_line(text, ['Destinataire principal', 'Destinataire', 'To']))
    cc = _split_recipients(_extract_label_line(text, ['Copie', 'Cc']))
    subject = _extract_label_line(text, ['Sujet', 'Subject'])
    body = _extract_body(text)
    if len(to) != 1:
        blockers.append('exactly_one_primary_recipient_required')
    if len(cc) > 5:
        blockers.append('too_many_cc_recipients')
    for email in [*to, *cc]:
        if not EMAIL_RE.match(email):
            blockers.append(f'invalid_recipient_email:{email}')
    if not subject:
        blockers.append('missing_subject')
    if not body or len(body) < 40:
        blockers.append('missing_or_too_short_body')
    if re.search(r'\b(Bcc|Cci)\s*:', text, re.I):
        blockers.append('bcc_not_allowed_for_approved_gmail_task')
    not_before = _parse_not_before(norm)
    if not_before:
        today = datetime.now(ZoneInfo('Europe/Paris')).date().isoformat()
        if today < not_before:
            blockers.append(f'not_before_date_not_reached:{not_before}')
    return {
        'matched': True,
        'blockingReasons': sorted(set(blockers)),
        'to': to,
        'cc': cc,
        'subject': subject.strip(),
        'body': body,
        'notBefore': not_before,
        'attachmentNames': [],
        'source': source,
    }

def google_access_token() -> str:
    creds = read_json(GOOGLE_CREDS, {}).get('installed', {})
    tokens = read_json(GOOGLE_TOKENS, {})
    r = requests.post(
        creds['token_uri'],
        data={'client_id': creds['client_id'], 'client_secret': creds['client_secret'], 'refresh_token': tokens['refresh_token'], 'grant_type': 'refresh_token'},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()['access_token']

def legacy_gmail_read_enabled() -> bool:
    return os.environ.get('RBW_ALLOW_LEGACY_GMAIL_READ', '0').strip().lower() in {'1', 'true', 'yes'}


def gmail_search(access: str, query: str, max_results: int = 10) -> list[dict[str, object]]:
    if not legacy_gmail_read_enabled():
        from lib.rbw_sovereign_data_client import RbwSovereignDataClient
        res = RbwSovereignDataClient().search_artifacts(query, source_kinds=['gmail', 'm365_mail'], limit=min(max_results, 50))
        hits = res.get('hits') if isinstance(res.get('hits'), list) else res.get('results')
        if not isinstance(hits, list):
            return []
        out: list[dict[str, object]] = []
        for h in hits:
            if isinstance(h, dict):
                ext = h.get('external_id') or h.get('externalId') or h.get('id')
                if ext:
                    out.append({'id': str(ext)})
        return out[:max_results]
    r = requests.get(f'{GMAIL_BASE}/users/me/messages', headers={'Authorization': f'Bearer {access}'}, params={'q': query, 'maxResults': max_results}, timeout=30)
    r.raise_for_status()
    raw_msgs = r.json().get('messages') or []
    return [{str(k): v for k, v in m.items()} for m in raw_msgs if isinstance(m, dict)]


def gmail_get(access: str, message_id: str) -> dict[str, object]:
    if not legacy_gmail_read_enabled():
        from lib.rbw_sovereign_data_client import RbwSovereignDataClient
        rows = RbwSovereignDataClient().list_email_artifacts(provider_slug='gmail', limit=100)
        for row in rows:
            if str(row.get('external_id') or row.get('externalId') or '') == message_id:
                meta_obj = row.get('metadata_json')
                meta: dict[str, object] = dict(meta_obj) if isinstance(meta_obj, dict) else {}
                headers = [
                    {'name': 'Subject', 'value': str(row.get('title') or '')},
                    {'name': 'From', 'value': str(meta.get('from') or row.get('owner_actor_email') or '')},
                    {'name': 'To', 'value': str(meta.get('to') or '')},
                    {'name': 'Cc', 'value': str(meta.get('cc') or '')},
                ]
                raw_labels = meta.get('labelIds')
                label_ids = [str(x) for x in raw_labels] if isinstance(raw_labels, list) else []
                return {
                    'id': message_id,
                    'threadId': str(row.get('parent_external_id') or row.get('parentExternalId') or message_id),
                    'labelIds': label_ids,
                    'snippet': str(row.get('snippet') or ''),
                    'payload': {'headers': headers, 'parts': []},
                }
        return {'id': message_id, 'threadId': message_id, 'labelIds': [], 'snippet': '', 'payload': {'headers': [], 'parts': []}}
    r = requests.get(f'{GMAIL_BASE}/users/me/messages/{message_id}', headers={'Authorization': f'Bearer {access}'}, params={'format': 'full'}, timeout=30)
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}

def _header(msg: dict[str, Any], name: str) -> str:
    for h in (msg.get('payload') or {}).get('headers') or []:
        if str(h.get('name') or '').lower() == name.lower():
            return str(h.get('value') or '')
    return ''

def _payload_blob(payload: dict[str, Any]) -> str:
    out = json.dumps(payload, ensure_ascii=False)[:2000]
    for part in payload.get('parts') or []:
        out += '\n' + _payload_blob(part)
    return out

def _attachment_names(payload: dict[str, Any]) -> list[str]:
    names = []
    filename = str(payload.get('filename') or '').strip()
    if filename:
        names.append(filename)
    for part in payload.get('parts') or []:
        names.extend(_attachment_names(part))
    return names

def _addr_list(header_value: str) -> list[str]:
    return sorted({str(email or '').strip().lower() for _name, email in getaddresses([header_value]) if str(email or '').strip()})

def verify_sent_message(access: str, message_id: str, parsed: dict[str, object], identity: dict[str, object] | None = None) -> dict[str, object]:
    msg = gmail_get(access, message_id)
    raw_labels = msg.get('labelIds')
    labels = {str(lbl) for lbl in raw_labels} if isinstance(raw_labels, list) else set()
    subject = _header(msg, 'Subject')
    raw_payload = msg.get('payload')
    payload: dict[str, object] = raw_payload if isinstance(raw_payload, dict) else {}
    body_blob = _payload_blob(payload)
    attachment_names = _attachment_names(payload)
    raw_to = parsed.get('to')
    raw_cc = parsed.get('cc')
    expected_to = sorted(str(x) for x in raw_to) if isinstance(raw_to, list) else []
    expected_cc = sorted(str(x) for x in raw_cc) if isinstance(raw_cc, list) else []
    checks = {
        'sentLabelPresent': 'SENT' in labels,
        'toMatches': _addr_list(_header(msg, 'To')) == expected_to,
        'ccMatches': _addr_list(_header(msg, 'Cc')) == expected_cc,
        'subjectMatches': normalize_detection_text(subject) == normalize_detection_text(str(parsed.get('subject') or '')),
        'attachmentCountMatches': len(attachment_names) == 0,
        'signaturePresent': bool((identity or {}).get('signaturePresent')) and ('robinswood' in normalize_detection_text(body_blob) or 'thibault fritsch' in normalize_detection_text(body_blob)),
    }
    return {
        'ok': all(checks.values()),
        'messageId': msg.get('id'),
        'threadId': msg.get('threadId'),
        'gmailUrl': f"https://mail.google.com/mail/u/0/#all/{msg.get('id')}",
        'from': _header(msg, 'From'),
        'to': _header(msg, 'To'),
        'cc': _header(msg, 'Cc'),
        'subject': subject,
        'labelIds': list(labels),
        'attachmentNames': attachment_names,
        'attachmentCount': len(attachment_names),
        'checks': checks,
    }

def build_mime(access: str, parsed: dict[str, object]) -> tuple[EmailMessage, dict[str, object]]:
    from gmail_default_signature import apply_gmail_default_signature
    signed_plain, signed_html, identity = apply_gmail_default_signature(access, None, str(parsed['body']), None, require=True)
    msg = EmailMessage()
    msg['From'] = identity.get('fromHeader') or identity.get('senderEmail') or 'thibault@robinswood.io'
    raw_to = parsed.get('to')
    raw_cc = parsed.get('cc')
    to_list = [str(x) for x in raw_to] if isinstance(raw_to, list) else []
    cc_list = [str(x) for x in raw_cc] if isinstance(raw_cc, list) else []
    msg['To'] = ', '.join(to_list)
    if cc_list:
        msg['Cc'] = ', '.join(cc_list)
    msg['Subject'] = str(Header(str(parsed.get('subject') or ''), 'utf-8'))
    msg['X-RBW-Agent-Task-Send'] = 'operator-approved-exact-gmail-task-no-attachment'
    msg.set_content(signed_plain, subtype='plain', charset='utf-8')
    msg.add_alternative(signed_html or ('<div>' + html.escape(signed_plain).replace('\n', '<br>') + '</div>'), subtype='html', charset='utf-8')
    return msg, identity

def send_raw_gmail(access: str, msg: EmailMessage) -> dict[str, object]:
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip('=')
    r = requests.post(f'{GMAIL_BASE}/users/me/messages/send', headers={'Authorization': f'Bearer {access}', 'Content-Type': 'application/json'}, json={'raw': raw}, timeout=30)
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def send_approved(access: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    """Écriture sortante Gmail approuvée et isolée (aucune lecture Gmail implicite)."""
    r = requests.post(
        f'{GMAIL_BASE}/users/me/messages/send',
        headers={'Authorization': f'Bearer {access}', 'Content-Type': 'application/json'},
        json={'threadId': thread_id, 'raw': raw_b64},
        timeout=20,
    )
    r.raise_for_status()
    sent = r.json()
    sent_dict = {str(k): v for k, v in sent.items()} if isinstance(sent, dict) else {}
    sent_id = str(sent_dict.get('id') or '')
    if not sent_id:
        raise RuntimeError('gmail_send_missing_id')
    if legacy_gmail_read_enabled():
        verified = gmail_get(access, sent_id)
        v_labels = verified.get('labelIds')
        return {
            'id': sent_id,
            'threadId': str(verified.get('threadId') or thread_id),
            'labelIds': [str(x) for x in v_labels] if isinstance(v_labels, list) else [],
        }
    s_labels = sent_dict.get('labelIds')
    return {
        'id': sent_id,
        'threadId': str(sent_dict.get('threadId') or thread_id),
        'labelIds': [str(x) for x in s_labels] if isinstance(s_labels, list) else ['SENT'],
    }


def create_draft(access: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    """Création de brouillon Gmail isolée dans le module d'écritures approuvées."""
    r = requests.post(
        f'{GMAIL_BASE}/users/me/drafts',
        headers={'Authorization': f'Bearer {access}'},
        json={'message': {'threadId': thread_id, 'raw': raw_b64}},
        timeout=20,
    )
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def update_draft(access: str, draft_id: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    """Mise à jour de brouillon Gmail isolée."""
    r = requests.put(
        f'{GMAIL_BASE}/users/me/drafts/{draft_id}',
        headers={'Authorization': f'Bearer {access}'},
        json={'id': draft_id, 'message': {'threadId': thread_id, 'raw': raw_b64}},
        timeout=20,
    )
    if r.status_code == 404:
        return create_draft(access, thread_id=thread_id, raw_b64=raw_b64)
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def delete_draft(access: str, draft_id: str) -> None:
    if not draft_id or draft_id.startswith(('DRY-', 'local-')):
        return
    r = requests.delete(f'{GMAIL_BASE}/users/me/drafts/{draft_id}', headers={'Authorization': f'Bearer {access}'}, timeout=20)
    if r.status_code not in (200, 204, 404):
        r.raise_for_status()


def ensure_labels(access: str, label_names: dict[str, str]) -> dict[str, str]:
    r = requests.get(f'{GMAIL_BASE}/users/me/labels', headers={'Authorization': f'Bearer {access}'}, timeout=20)
    r.raise_for_status()
    existing = {str(lbl.get('name')): str(lbl.get('id')) for lbl in (r.json().get('labels') or []) if isinstance(lbl, dict) and lbl.get('name') and lbl.get('id')}
    resolved: dict[str, str] = {}
    for key, name in label_names.items():
        if name in existing:
            resolved[key] = existing[name]
            continue
        created = requests.post(
            f'{GMAIL_BASE}/users/me/labels',
            headers={'Authorization': f'Bearer {access}'},
            json={'name': name, 'labelListVisibility': 'labelShow', 'messageListVisibility': 'show'},
            timeout=20,
        )
        if created.ok:
            resolved[key] = str(created.json()['id'])
        elif created.status_code == 409:
            refreshed = requests.get(f'{GMAIL_BASE}/users/me/labels', headers={'Authorization': f'Bearer {access}'}, timeout=20).json()
            for lbl in refreshed.get('labels') or []:
                if isinstance(lbl, dict) and lbl.get('name') == name:
                    resolved[key] = str(lbl['id'])
                    break
        else:
            created.raise_for_status()
    return resolved


def apply_label(
    access: str,
    message_id: str,
    add_label_ids: list[str],
    *,
    remove_label_ids: list[str] | None = None,
    archive_and_read: bool = False,
) -> None:
    """Application de labels Gmail isolée dans le module d'écritures approuvées."""
    payload: dict[str, object] = {'addLabelIds': [lid for lid in add_label_ids if lid]}
    removes = list(remove_label_ids or [])
    if archive_and_read:
        for lbl in ('UNREAD', 'INBOX'):
            if lbl not in removes:
                removes.append(lbl)
    if removes:
        payload['removeLabelIds'] = removes
    r = requests.post(f'{GMAIL_BASE}/users/me/messages/{message_id}/modify', headers={'Authorization': f'Bearer {access}'}, json=payload, timeout=20)
    r.raise_for_status()

def _markdown_result(status: str, parsed: dict[str, Any], verification: dict[str, Any] | None, blockers: list[str] | None = None) -> str:
    lines = [
        f'Status: {status}', '', '## Action appliquée',
        f"- Destinataire : {', '.join(parsed.get('to') or []) or 'n/a'}",
        f"- Copie : {', '.join(parsed.get('cc') or []) or 'aucune'}",
        f"- Sujet : {parsed.get('subject') or 'n/a'}",
        '- Pièces jointes : aucune',
    ]
    if verification:
        lines += ['', '## Vérification utilisateur',
            f"- Gmail messageId : {verification.get('messageId')}",
            f"- ThreadId : {verification.get('threadId')}",
            f"- Lien : {verification.get('gmailUrl')}",
            f"- Label envoyé présent : {verification.get('checks', {}).get('sentLabelPresent')}",
            f"- Destinataire conforme : {verification.get('checks', {}).get('toMatches')}",
            f"- Copie conforme : {verification.get('checks', {}).get('ccMatches')}",
            f"- Sujet conforme : {verification.get('checks', {}).get('subjectMatches')}",
            f"- Signature Gmail présente : {verification.get('checks', {}).get('signaturePresent')}"]
    if blockers:
        lines += ['', '## Blocages'] + [f'- {b}' for b in blockers]
    return '\n'.join(lines).strip()

def execute_approved_gmail_send(task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    parsed = parse_approved_gmail_send_task(task)
    if not parsed.get('matched'):
        return {'matched': False, 'ok': False, 'status': 'not_matched', 'blockingReasons': ['not_an_approved_gmail_send_task']}
    blockers = list(parsed.get('blockingReasons') or [])
    if blockers:
        return {'matched': True, 'ok': False, 'status': 'needs_review', 'blockingReasons': blockers, 'parsed': parsed, 'markdown': _markdown_result('needs_review', parsed, None, blockers)}
    access = google_access_token()
    duplicate_query = f'in:sent newer_than:7d to:{parsed["to"][0]} subject:"{parsed["subject"]}"'
    duplicates = gmail_search(access, duplicate_query, 10)
    if duplicates:
        verification = verify_sent_message(access, str(duplicates[0]['id']), parsed, {'signaturePresent': True})
        if verification.get('ok'):
            return {'matched': True, 'ok': True, 'status': 'already_sent', 'duplicateQuery': duplicate_query, 'gmailMessageId': verification.get('messageId'), 'gmailThreadId': verification.get('threadId'), 'gmailUrl': verification.get('gmailUrl'), 'verification': verification, 'parsed': parsed, 'markdown': _markdown_result('already_sent_recent_duplicate_verified', parsed, verification)}
        return {'matched': True, 'ok': False, 'status': 'needs_review', 'blockingReasons': ['recent_duplicate_found_but_verification_mismatch'], 'duplicateQuery': duplicate_query, 'verification': verification, 'parsed': parsed, 'markdown': _markdown_result('needs_review_duplicate_mismatch', parsed, verification, ['recent_duplicate_found_but_verification_mismatch'])}
    msg, identity = build_mime(access, parsed)
    sent = send_raw_gmail(access, msg)
    verification = verify_sent_message(access, str(sent['id']), parsed, identity)
    ok = bool(verification.get('ok'))
    return {'matched': True, 'ok': ok, 'status': 'sent_verified' if ok else 'sent_verification_failed', 'blockingReasons': [] if ok else ['sent_but_post_send_verification_failed'], 'gmailMessageId': sent.get('id'), 'gmailThreadId': sent.get('threadId'), 'gmailUrl': verification.get('gmailUrl'), 'verification': verification, 'signature': {k: identity.get(k) for k in ['senderEmail', 'sendAsEmail', 'signaturePresent', 'signatureHash', 'signatureLength']}, 'parsed': parsed, 'markdown': _markdown_result('sent_verified' if ok else 'sent_verification_failed', parsed, verification, [] if ok else ['sent_but_post_send_verification_failed'])}
