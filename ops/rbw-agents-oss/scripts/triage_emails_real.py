#!/usr/bin/env python3
from __future__ import annotations

import base64
import html
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests

try:
    from listmonk_notify import send_listmonk_notification
except Exception:  # pragma: no cover - fallback to Gmail API below
    send_listmonk_notification = None

WS = Path('/home/craft/.craft-agent/workspaces/my-workspace-2')
CAM = WS / 'campaigns'
OPS = CAM / 'ops'
OPS.mkdir(parents=True, exist_ok=True)
STATE_PATH = CAM / 'triage-state.json'
CONTROL_LOG = CAM / 'campaign-control-log.jsonl'
REPORT_JSON = OPS / 'triage-emails-last.json'
REPORT_MD = OPS / 'triage-emails-last.md'
GMAIL_AUDIT_JSON = OPS / 'gmail-recent-audit-last.json'
GMAIL_AUDIT_MD = OPS / 'gmail-recent-audit-last.md'
INBOUND_LEDGER_JSONL = OPS / 'inbound-email-reply-ledger.jsonl'
INBOUND_LAST_JSON = OPS / 'inbound-email-replies-last.json'
INBOUND_LAST_MD = OPS / 'inbound-email-replies-last.md'
INBOUND_QUARANTINE_JSONL = OPS / 'inbound-email-reply-quarantine.jsonl'
INBOUND_QUARANTINE_LAST_JSON = OPS / 'inbound-email-reply-quarantine-last.json'
INBOUND_QUARANTINE_LAST_MD = OPS / 'inbound-email-reply-quarantine-last.md'
RESPONSE_LOG = CAM / 'response-log.json'
SELLSY_SYNC_STATE = OPS / 'inbound-email-sellsy-task-state.json'
ALERT_STATE_PATH = CAM / 'email-alert-state.json'
OUTBOUND_MAILER_LEDGER = OPS / 'autonomous-audited-outbound-mailer-ledger.jsonl'
PARTNER_WATCH_CONFIG = Path('/srv/rbw-agents-oss/config/partner-program-inbound-watch.json')
PARTNER_WATCH_LEDGER_JSONL = OPS / 'partner-program-inbound-watch-ledger.jsonl'
PARTNER_WATCH_LAST_JSON = OPS / 'partner-program-inbound-watch-last.json'
PARTNER_WATCH_LAST_MD = OPS / 'partner-program-inbound-watch-last.md'
GOOGLE_CREDS = Path('/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json')
GOOGLE_TOKENS = Path('/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json')

RECEIVED_QUERY = 'in:anywhere -from:me -in:chats'
SENT_QUERY = 'in:sent -in:chats'
TRIAGE_QUERY = 'in:inbox newer_than:14d -subject:"CRAFT-SERVER-DIGEST" -subject:"OSS-SERVER-DIGEST" -subject:"OSS Mail"'

NOISE_TERMS = [
    'newsletter', 'unsubscribe', 'désabonner', 'desabonner', 'no-reply', 'noreply',
    'do not reply', 'mailer-daemon', 'postmaster', 'digest', 'notification',
    'calendar notification', 'google alerts', 'github notification', 'linkedin notification',
    'réponse automatique', 'reponse automatique', 'automatic reply', 'auto-reply', 'out of office',
    'confirmation de commande', 'livraison', 'receipt', 'reçu', 'recu', 'shipping',
]
CRITICAL_TERMS = [
    'security', 'sécurité', 'securite', 'payment failed', 'paiement refusé', 'paiement refuse',
    'bounce', 'undelivered', 'non remis', 'action required', 'urgent', 'deadline', 'échéance', 'echeance',
]
CATEGORY_TERMS = {
    'urgent': ['urgent', 'asap', 'deadline', 'échéance', 'echeance', 'today', 'demain', 'avant le', 'action required'],
    'finance': ['facture', 'invoice', 'paiement', 'payment', 'reçu', 'recu', 'receipt', 'devis', 'quote', 'tva', 'sepa', 'inqom', 'pennylane', 'gocardless'],
    'client': ['client', 'prospect', 'partenaire', 'partner', 'partnership', 'partenariat', 'contrat', 'proposal', 'proposition', 'devis', 'audit', 'mission', 'saxium', 'jlm', 'expert rh', 'budget', 'prix', 'tarif', 'intéress', 'interess', 'démo', 'demo', 'diagnostic'],
    'campaign': ['conference', 'cfp', 'speaker', 'podcast', 'webinar', 'avant le flow', 'tribune', 'journaliste', 'média', 'media', 'press', 'presse', 'saasiest', 'publication', 'interview'],
    'ao': ['ao', 'appel d', 'tender', 'marché public', 'marche public', 'kedge', 'aws-achat', 'dossier', 'depot', 'soumission'],
    'docs': ['pièce jointe', 'piece jointe', 'attached', 'attachment', 'document', 'pdf', 'drive', 'fichier', 'xlsx', 'docx'],
    'automation': ['oss', 'agent', 'automation', 'automatisation', 'workflow', 'campaign', 'campagne', 'script'],
    'meeting': ['rdv', 'rendez-vous', 'meeting', 'call', 'visio', 'zoom', 'meet', 'teams', 'calendly', 'agenda'],
}
ACTIONABLE_CATEGORIES = {'urgent', 'finance', 'client', 'campaign', 'ao', 'docs', 'meeting'}
RELATIONSHIP_TERMS = [
    'client', 'prospect', 'partenaire', 'partner', 'partnership', 'partenariat', 'mission',
    'devis', 'proposal', 'proposition', 'contrat', 'budget', 'prix', 'tarif', 'rdv', 'rendez-vous',
    'call', 'demo', 'démo', 'interess', 'intéress', 'objection', 'question', 'besoin', 'available',
    'disponible', 'souhait', 'ok pour', 'merci pour votre retour', 'suite à votre', 're:', 'ré:'
]
SYSTEM_SENDER_TERMS = [
    'no-reply', 'noreply', 'do-not-reply', 'donotreply', 'mailer-daemon', 'postmaster',
    'notification', 'notifications', 'newsletter', 'updates', 'digest', 'alerts', 'robot', 'bot@',
    'no_reply', 'wordpress@'
]
SYSTEM_NON_ACTIONABLE_TERMS = [
    'oss mail', 'code de vérification', 'code verification', 'verification code', "justificatif d'achat",
    "reçu d'achat", 'purchase receipt', 'billet sncf', 'nouveau billet', 'réservation pour', 'reservation for'
]
SERVICE_DOMAINS = [
    'accounts.google.com', 'google.com', 'github.com', 'sncf', 'airbnb.com', 'email.apple.com',
    'qonto.com', 'ovhcloud.com', 'metricool.com', 'connect.sncf', 'infos.sncf', 'monidentifiant.sncf'
]
MARKETING_BLAST_TERMS = [
    'newsletter', 'désabonner', 'desabonner', 'unsubscribe', 'webinaire', 'webinar', 'découvrez',
    'decouvrez', 'promo', 'offre spéciale', 'event@mail', 'evenement@mail', 'invitation gratuite'
]
EVENT_TRANSACTIONAL_TERMS = [
    'qr code', 'qrcode', 'badge', 'billet', 'ticket', 'confirmation de ton inscription',
    'confirmation de votre inscription', 'confirmation inscription', 'prépare-toi', 'prepare-toi',
    'congrès 2026', 'congres 2026', 'ton inscription', 'votre inscription', 'rendez-vous à nice',
]
SELF_ALERT_SUBJECT_PREFIXES = ('oss mail', 'craft-server-digest', 'oss-server-digest')
OWN_EMAILS = {'thibault@robinswood.io'}
INTERNAL_DOMAINS = {'robinswood.io'}

OWNER_BY_CATEGORY = {
    'finance': 'finance-accounting-agent',
    'client': 'sales-response-qualifier',
    'campaign': 'campaign-response-agent',
    'ao': 'ao-day-ops-master',
    'docs': 'document-intake-agent',
    'automation': 'oss-operations-agent',
    'meeting': 'calendar-followup-agent',
    'urgent': 'operator-escalation-watcher',
    'other': 'triage-emails-multi-sources-master',
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(timezone.utc)
    except Exception:
        pass
    try:
        return parsedate_to_datetime(raw).astimezone(timezone.utc)
    except Exception:
        return None


def read_json(path: Path, default: Any):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + '\n')


def gmail_access() -> str:
    creds = read_json(GOOGLE_CREDS, {}).get('installed', {})
    tokens = read_json(GOOGLE_TOKENS, {})
    r = requests.post(
        creds['token_uri'],
        data={
            'client_id': creds['client_id'],
            'client_secret': creds['client_secret'],
            'refresh_token': tokens['refresh_token'],
            'grant_type': 'refresh_token',
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()['access_token']


def legacy_gmail_read_enabled() -> bool:
    return os.environ.get('RBW_ALLOW_LEGACY_GMAIL_READ', '0').strip().lower() in {'1', 'true', 'yes'}


def gmail_profile(access: str) -> dict[str, object]:
    if not legacy_gmail_read_enabled():
        return {'emailAddress': os.environ.get('RBW_MAILBOX_ADDRESS', 'thibault@robinswood.io'), 'source': 'sovereign_pg19'}
    r = requests.get(
        'https://gmail.googleapis.com/gmail/v1/users/me/profile',
        headers={'Authorization': f'Bearer {access}'},
        timeout=30,
    )
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def gmail_list(access: str, query: str, max_results: int = 40) -> list[dict[str, object]]:
    if not legacy_gmail_read_enabled():
        from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError
        try:
            rows = RbwSovereignDataClient().list_email_artifacts(provider_slug='gmail', limit=max_results)
        except SovereignDataError:
            return []
        refs: list[dict[str, object]] = []
        for row in rows:
            ext = row.get('external_id') or row.get('externalId') or row.get('id')
            if ext:
                refs.append({'id': str(ext), 'threadId': str(row.get('parent_external_id') or row.get('parentExternalId') or '')})
        return refs[:max_results]
    messages: list[dict[str, object]] = []
    page_token: str | None = None
    while len(messages) < max_results:
        params: dict[str, str | int] = {'q': query, 'maxResults': min(100, max_results - len(messages))}
        if page_token:
            params['pageToken'] = page_token
        r = requests.get(
            'https://gmail.googleapis.com/gmail/v1/users/me/messages',
            headers={'Authorization': f'Bearer {access}'},
            params=params,
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
        for m in payload.get('messages', []):
            if isinstance(m, dict):
                messages.append({str(k): v for k, v in m.items()})
        page_token = str(payload['nextPageToken']) if payload.get('nextPageToken') else None
        if not page_token:
            break
    return messages[:max_results]


def gmail_get(access: str, msg_id: str, fmt: str = 'full') -> dict[str, object]:
    if not legacy_gmail_read_enabled():
        from lib.inbound_mail_gmail import _artifact_to_gmail_message
        from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError
        try:
            rows = RbwSovereignDataClient().list_email_artifacts(provider_slug='gmail', limit=200)
        except SovereignDataError:
            return {'id': msg_id, 'threadId': msg_id, 'labelIds': [], 'snippet': '', 'payload': {'headers': [], 'parts': []}}
        for row in rows:
            if str(row.get('external_id') or row.get('externalId') or row.get('id') or '') == msg_id:
                return _artifact_to_gmail_message(row)
        return {'id': msg_id, 'threadId': msg_id, 'labelIds': [], 'snippet': '', 'payload': {'headers': [], 'parts': []}}
    r = requests.get(
        f'https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}',
        headers={'Authorization': f'Bearer {access}'},
        params={
            'format': fmt,
            'metadataHeaders': ['Subject', 'From', 'To', 'Cc', 'Date', 'Message-ID', 'In-Reply-To', 'References'],
        },
        timeout=30,
    )
    r.raise_for_status()
    decoded = r.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def gmail_mark_read(access: str, msg_id: str) -> None:
    from lib.approved_gmail_send import apply_label
    apply_label(access, msg_id, [], remove_label_ids=['UNREAD'])


def header(msg: dict[str, Any], name: str) -> str:
    for row in msg.get('payload', {}).get('headers', []) or []:
        if row.get('name', '').lower() == name.lower():
            return row.get('value', '')
    return ''


def decode_b64(data: str | None) -> str:
    if not data:
        return ''
    try:
        padded = data + '=' * ((4 - len(data) % 4) % 4)
        return base64.urlsafe_b64decode(padded).decode('utf-8', errors='replace')
    except Exception:
        return ''


def html_to_text(value: str) -> str:
    value = re.sub(r'(?is)<(script|style).*?</\1>', ' ', value or '')
    value = re.sub(r'(?i)<br\s*/?>', '\n', value)
    value = re.sub(r'(?i)</(div|p|li|tr)>', '\n', value)
    value = re.sub(r'<[^>]+>', ' ', value)
    value = html.unescape(value)
    return re.sub(r'\n{3,}', '\n\n', value).strip()


def extract_payload(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    plain: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []

    def walk(part: dict[str, Any]) -> None:
        mime = part.get('mimeType', '')
        body = part.get('body', {}) or {}
        filename = part.get('filename') or ''
        if filename:
            attachments.append({
                'filename': filename,
                'mimeType': mime,
                'size': body.get('size', 0),
                'attachmentId': body.get('attachmentId'),
            })
        data = body.get('data')
        if data and mime.startswith('text/plain'):
            plain.append(decode_b64(data))
        elif data and mime.startswith('text/html'):
            html_parts.append(html_to_text(decode_b64(data)))
        for child in part.get('parts', []) or []:
            walk(child)

    walk(payload or {})
    text = '\n'.join(p for p in plain if p.strip()) or '\n'.join(p for p in html_parts if p.strip())
    text = re.sub(r'\r', '', text or '')
    text = re.sub(r'[ \t]{2,}', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return text, attachments


def domain_of(value: str) -> str:
    match = re.search(r'<([^>]+)>', value or '')
    addr = (match.group(1) if match else value or '').strip().lower()
    return addr.split('@')[-1] if '@' in addr else ''


def score_terms(text: str, terms: list[str]) -> int:
    low = text.lower()
    return sum(1 for term in terms if term in low)


def classify_message(subject: str, sender: str, to: str, snippet: str, body: str, attachments: list[dict[str, Any]]) -> dict[str, Any]:
    text = f'{subject}\n{sender}\n{to}\n{snippet}\n{body}'.lower()
    scores = {cat: score_terms(text, terms) for cat, terms in CATEGORY_TERMS.items()}
    categories = [cat for cat, score in scores.items() if score > 0]
    primary = max(scores.items(), key=lambda kv: kv[1])[0] if any(scores.values()) else 'other'
    if 'urgent' in categories:
        primary = 'urgent'
    is_noise = any(term in text for term in NOISE_TERMS)
    is_critical = any(term in text for term in CRITICAL_TERMS)
    has_question = '?' in text or any(k in text for k in ['pouvez-vous', 'peux-tu', 'can you', 'could you', 'would you', 'merci de', 'please submit', 'souhaitez-vous'])
    has_attachment_signal = bool(attachments) or any(k in text for k in ['attached', 'attachment', 'pièce jointe', 'piece jointe', 'pdf', 'document'])
    has_link = bool(re.search(r'https?://', text))
    action_type = 'noise_review'
    if primary == 'finance':
        action_type = 'finance_document_or_payment_followup'
    elif primary == 'client':
        action_type = 'client_followup_or_sales_response'
    elif primary == 'campaign':
        action_type = 'campaign_reply_or_submission_followup'
    elif primary == 'ao':
        action_type = 'ao_portal_or_tender_followup'
    elif primary == 'docs':
        action_type = 'document_intake_or_attachment_review'
    elif primary == 'meeting':
        action_type = 'calendar_or_meeting_followup'
    elif primary == 'automation':
        action_type = 'oss_operations_followup'
    elif primary == 'urgent':
        action_type = 'urgent_operator_escalation'
    elif has_question:
        action_type = 'human_or_agent_reply_needed'
    confidence = 'high' if (scores.get(primary, 0) >= 2 or primary == 'urgent') else ('medium' if categories or has_question or has_attachment_signal else 'low')
    return {
        'category': primary,
        'categories': categories,
        'scores': scores,
        'isNoise': bool(is_noise and not is_critical and not has_question),
        'isCritical': bool(is_critical),
        'questionOrRequest': bool(has_question),
        'hasAttachmentSignal': bool(has_attachment_signal),
        'hasLink': bool(has_link),
        'actionType': action_type,
        'ownerAgent': OWNER_BY_CATEGORY.get(primary, OWNER_BY_CATEGORY['other']),
        'confidence': confidence,
    }


def compact_message(msg: dict[str, Any], bucket: str) -> dict[str, Any]:
    payload = msg.get('payload', {}) or {}
    body, attachments = extract_payload(payload)
    subject = header(msg, 'Subject')
    sender = header(msg, 'From')
    to = header(msg, 'To')
    classification = classify_message(subject, sender, to, msg.get('snippet', ''), body, attachments)
    parsed_date = parse_dt(header(msg, 'Date'))
    return {
        'bucket': bucket,
        'id': msg.get('id'),
        'threadId': msg.get('threadId'),
        'labelIds': msg.get('labelIds', []),
        'date': parsed_date.isoformat().replace('+00:00', 'Z') if parsed_date else header(msg, 'Date'),
        'subject': subject,
        'from': sender,
        'to': to,
        'cc': header(msg, 'Cc'),
        'senderDomain': domain_of(sender),
        'recipientDomain': domain_of(to),
        'snippet': msg.get('snippet', ''),
        'bodyPreview': body[:1200],
        'bodyLength': len(body),
        'attachments': attachments,
        'hasAttachments': bool(attachments),
        'messageIdHeader': header(msg, 'Message-ID'),
        'inReplyTo': header(msg, 'In-Reply-To'),
        'references': header(msg, 'References'),
        'classification': classification,
    }


def collect_recent_bucket(access: str, bucket: str, query: str, max_results: int = 100) -> list[dict[str, Any]]:
    rows = []
    for item in gmail_list(access, query, max_results=max_results):
        try:
            rows.append(compact_message(gmail_get(access, item['id'], fmt='full'), bucket))
        except Exception as exc:
            rows.append({'bucket': bucket, 'id': item.get('id'), 'error': f'{type(exc).__name__}: {exc}'})
    return rows


def summarize_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    categories = Counter()
    action_types = Counter()
    domains = Counter()
    requests = noise = attachments = links = errors = 0
    action_candidates = []
    dates = []
    for row in rows:
        if row.get('error'):
            errors += 1
            continue
        cls = row.get('classification') or {}
        categories[str(cls.get('category') or 'other')] += 1
        action_types[str(cls.get('actionType') or 'unknown')] += 1
        domain = row.get('senderDomain') if row.get('bucket') == 'received' else row.get('recipientDomain')
        if domain:
            domains[domain] += 1
        if cls.get('questionOrRequest'):
            requests += 1
        if cls.get('isNoise'):
            noise += 1
        if cls.get('hasAttachmentSignal'):
            attachments += 1
        if cls.get('hasLink'):
            links += 1
        parsed = parse_dt(row.get('date'))
        if parsed:
            dates.append(parsed)
        if cls.get('confidence') in {'high', 'medium'} and not cls.get('isNoise'):
            action_candidates.append({
                'id': row.get('id'),
                'threadId': row.get('threadId'),
                'date': row.get('date'),
                'subject': row.get('subject'),
                'from': row.get('from'),
                'to': row.get('to'),
                'actionType': cls.get('actionType'),
                'ownerAgent': cls.get('ownerAgent'),
                'confidence': cls.get('confidence'),
                'category': cls.get('category'),
                'hasAttachments': row.get('hasAttachments'),
                'hasLink': cls.get('hasLink'),
            })
    return {
        'count': len(rows),
        'errors': errors,
        'dateRange': [min(dates).isoformat().replace('+00:00', 'Z'), max(dates).isoformat().replace('+00:00', 'Z')] if dates else [],
        'categories': categories.most_common(),
        'actionTypes': action_types.most_common(),
        'topDomains': domains.most_common(20),
        'questionOrRequestCount': requests,
        'noiseCount': noise,
        'attachmentSignalCount': attachments,
        'linkCount': links,
        'actionCandidates': action_candidates[:40],
    }


def correlate_received_to_sent(received: list[dict[str, Any]], sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sent_threads = {row.get('threadId'): row for row in sent if row.get('threadId')}
    out = []
    for row in received:
        thread_id = row.get('threadId')
        if thread_id and thread_id in sent_threads:
            sent_row = sent_threads[thread_id]
            out.append({
                'threadId': thread_id,
                'receivedId': row.get('id'),
                'sentId': sent_row.get('id'),
                'receivedSubject': row.get('subject'),
                'sentSubject': sent_row.get('subject'),
                'receivedFrom': row.get('from'),
                'sentTo': sent_row.get('to'),
                'actionType': (row.get('classification') or {}).get('actionType'),
                'ownerAgent': (row.get('classification') or {}).get('ownerAgent'),
            })
    return out[:50]


def write_audit_report(access: str, profile: dict[str, Any]) -> dict[str, Any]:
    received = collect_recent_bucket(access, 'received', RECEIVED_QUERY, 100)
    sent = collect_recent_bucket(access, 'sent', SENT_QUERY, 100)
    received_summary = summarize_bucket(received)
    sent_summary = summarize_bucket(sent)
    correlations = correlate_received_to_sent(received, sent)
    report = {
        'generatedAt': now_iso(),
        'contractVersion': 'gmail-recent-audit-v1',
        'capabilityId': 'gmail-recent-audit',
        'ok': True,
        'status': 'processed',
        'profileEmail': profile.get('emailAddress'),
        'queries': {'received': RECEIVED_QUERY, 'sent': SENT_QUERY},
        'counts': {
            'received': len(received),
            'sent': len(sent),
            'correlatedThreads': len(correlations),
            'receivedActionCandidates': len(received_summary.get('actionCandidates') or []),
            'sentActionCandidates': len(sent_summary.get('actionCandidates') or []),
        },
        'summaries': {'received': received_summary, 'sent': sent_summary},
        'correlatedThreads': correlations,
        'samples': {
            'received': received[:100],
            'sent': sent[:100],
        },
        'artifacts': {'reportJson': str(GMAIL_AUDIT_JSON), 'reportMd': str(GMAIL_AUDIT_MD)},
        'updatedBy': 'triage-emails-real',
    }
    write_json(GMAIL_AUDIT_JSON, report)
    GMAIL_AUDIT_MD.write_text(markdown_audit(report), encoding='utf-8')
    return report


def markdown_audit(report: dict[str, Any]) -> str:
    lines = [
        f"# Gmail Recent Audit — {report['generatedAt']}",
        '',
        f"- Profile: {report.get('profileEmail')}",
        f"- Received analysed: {report['counts']['received']}",
        f"- Sent analysed: {report['counts']['sent']}",
        f"- Correlated received↔sent threads: {report['counts']['correlatedThreads']}",
        '',
    ]
    for label in ('received', 'sent'):
        summary = report['summaries'][label]
        lines += [f'## {label.title()}', f"- Date range: {summary.get('dateRange')}", f"- Categories: {summary.get('categories')}", f"- Action types: {summary.get('actionTypes')}", f"- Requests/questions: {summary.get('questionOrRequestCount')}", f"- Noise: {summary.get('noiseCount')}", f"- Attachment signals: {summary.get('attachmentSignalCount')}", '']
    lines += ['## Top action candidates']
    for item in (report['summaries']['received'].get('actionCandidates') or [])[:15]:
        lines.append(f"- [{item.get('category')}] {item.get('subject')} -> {item.get('ownerAgent')} / {item.get('actionType')}")
    return '\n'.join(lines) + '\n'



def sender_address(value: str) -> str:
    match = re.search(r'<([^>]+)>', value or '')
    return (match.group(1) if match else value or '').strip().lower()


def sender_looks_system(sender: str) -> bool:
    addr = sender_address(sender)
    low = (sender or '').lower()
    return any(term in low or term in addr for term in SYSTEM_SENDER_TERMS)


def is_self_generated_alert(sender: str, subject: str) -> bool:
    low_subject = (subject or '').strip().lower()
    low_sender = (sender or '').lower()
    return ('no-reply@robinswood.io' in low_sender or low_sender.startswith('robinswood <no-reply@')) and low_subject.startswith(SELF_ALERT_SUBJECT_PREFIXES)


def sender_domain_matches(sender: str, needles: list[str]) -> bool:
    addr = sender_address(sender)
    low = (sender or '').lower()
    domain = addr.split('@')[-1] if '@' in addr else low
    return any(n in low or n in domain or n in addr for n in needles)


def looks_like_marketing_blast(subject: str, sender: str, body: str) -> bool:
    text = f'{subject}\n{sender}\n{body[:500]}'.lower()
    return any(term in text for term in MARKETING_BLAST_TERMS)


def looks_like_event_transactional(subject: str, sender: str, body: str) -> bool:
    text = f'{subject}\n{sender}\n{body[:800]}'.lower()
    return any(term in text for term in EVENT_TRANSACTIONAL_TERMS)


def sender_is_internal(sender: str) -> bool:
    addr = sender_address(sender)
    domain = addr.split('@')[-1] if '@' in addr else ''
    return domain in INTERNAL_DOMAINS


def has_reply_subject(subject: str) -> bool:
    return bool(re.match(r'^\s*(re|ré|fw|fwd)\s*[:：]', subject or '', flags=re.I))


def has_reply_headers(compact: dict[str, Any] | None) -> bool:
    if not compact:
        return False
    return bool(compact.get('inReplyTo') or compact.get('references'))


def has_relationship_signal(classification: dict[str, Any], sender: str, subject: str, snippet: str, body: str, compact: dict[str, Any] | None = None) -> bool:
    text = f'{sender}\n{subject}\n{snippet}\n{body}'.lower()
    if sender_looks_system(sender) and not classification.get('questionOrRequest') and not classification.get('isCritical'):
        return False
    if has_reply_headers(compact):
        return True
    if re.match(r'^\s*(re|ré|fw|fwd)\s*[:：]', subject or '', flags=re.I):
        return True
    if classification.get('category') in ACTIONABLE_CATEGORIES:
        return True
    if classification.get('questionOrRequest'):
        return True
    return any(term in text for term in RELATIONSHIP_TERMS)


def is_actionable_message(compact: dict[str, Any]) -> bool:
    cls = compact.get('classification') or {}
    sender = compact.get('from', '')
    subject = compact.get('subject', '')
    body = compact.get('bodyPreview', '') or compact.get('snippet', '') or ''

    # This pipeline is for human client/prospect/partner replies and real business follow-ups.
    # Do not feed self-generated alerts, receipts, verification codes, SaaS notifications, newsletters,
    # travel/banking/provider notifications, or generic no-reply/system messages into the sales/Sellsy handoff log.
    if is_self_generated_alert(sender, subject):
        return False
    if sender_address(sender) in OWN_EMAILS or sender_is_internal(sender):
        return False
    if sender_looks_system(sender):
        return False
    if sender_domain_matches(sender, SERVICE_DOMAINS):
        return False
    if cls.get('isNoise') and not cls.get('isCritical') and not cls.get('questionOrRequest'):
        return False

    reply_like = has_reply_headers(compact) or has_reply_subject(subject)
    if looks_like_marketing_blast(subject, sender, body) and not reply_like:
        return False
    if looks_like_event_transactional(subject, sender, body) and not reply_like:
        return False

    business_category = cls.get('category') in {'client', 'campaign', 'meeting', 'finance', 'ao'}
    if not reply_like and not business_category:
        return False
    return has_relationship_signal(cls, sender, subject, compact.get('snippet', ''), body, compact)




PARTNER_CONFIRMATION_TERMS = [
    'confirm your new account', 'confirm your account', 'account confirmation',
    'confirm your email', 'verify your email', 'verify email', 'activate your account',
    'activation de votre compte', 'confirmez votre compte', 'confirmer votre compte',
]
PARTNER_REVIEW_TERMS = [
    'approved', 'approval', 'review', 'application', 'submission', 'marketplace',
    'partnership', 'partenariat', 'programme partenaire', 'partner program',
]
PARTNER_AUTOREPLY_TERMS = [
    'out of office', 'automatic reply', 'auto-reply', 'réponse automatique', 'absence du bureau',
]


def load_partner_watchlist() -> dict[str, Any]:
    raw = read_json(PARTNER_WATCH_CONFIG, {})
    if not isinstance(raw, dict) or not raw.get('enabled', False):
        return {'enabled': False, 'partners': [], 'alertAfter': None, 'policy': {}}
    partners = []
    for item in raw.get('partners', []):
        if not isinstance(item, dict) or item.get('enabled', True) is False:
            continue
        domain = str(item.get('domain') or '').strip().lower().lstrip('@')
        if not domain:
            continue
        partners.append({'domain': domain, 'label': str(item.get('label') or domain)})
    policy = raw.get('policy') if isinstance(raw.get('policy'), dict) else {}
    return {
        'enabled': True,
        'version': raw.get('version') or 'partner-program-inbound-watch-v1',
        'partners': partners,
        'alertAfter': raw.get('alertAfter'),
        'policy': {
            'notificationOnly': bool(policy.get('notificationOnly', True)),
            'autoOpenLinks': bool(policy.get('autoOpenLinks', False)),
            'autoMarkRead': bool(policy.get('autoMarkRead', False)),
            'sellsySync': bool(policy.get('sellsySync', False)),
            'externalSend': bool(policy.get('externalSend', False)),
        },
    }


def partner_for_sender(sender: str, watchlist: dict[str, Any]) -> dict[str, Any] | None:
    sender_domain = domain_of(sender)
    if not sender_domain:
        return None
    for partner in watchlist.get('partners', []):
        domain = str(partner.get('domain') or '').lower()
        if sender_domain == domain or sender_domain.endswith(f'.{domain}'):
            return partner
    return None


def partner_watch_signal(row: dict[str, Any], watchlist: dict[str, Any]) -> dict[str, Any] | None:
    if not watchlist.get('enabled'):
        return None
    partner = partner_for_sender(str(row.get('from') or ''), watchlist)
    if not partner:
        return None
    text = '\n'.join(str(row.get(key) or '') for key in ('subject', 'snippet', 'bodyPreview')).lower()
    is_confirmation = any(term in text for term in PARTNER_CONFIRMATION_TERMS)
    is_auto_reply = any(term in text for term in PARTNER_AUTOREPLY_TERMS)
    is_review = any(term in text for term in PARTNER_REVIEW_TERMS)
    sender_system = sender_looks_system(str(row.get('from') or ''))
    if is_confirmation:
        signal_type, confidence, requires_review = 'account_confirmation', 'high', True
    elif is_auto_reply:
        signal_type, confidence, requires_review = 'automated_partner_notice', 'high', False
    elif not sender_system:
        signal_type, confidence, requires_review = 'partner_human_reply', 'high', True
    elif is_review:
        signal_type, confidence, requires_review = 'partner_program_notice', 'medium', True
    else:
        signal_type, confidence, requires_review = 'partner_system_notice', 'low', False
    covered_by_triage = bool(row.get('actionable'))
    return {
        'id': row.get('id'),
        'gmailMessageId': row.get('id'),
        'threadId': row.get('threadId'),
        'gmailUrl': gmail_thread_url(row.get('threadId'), row.get('id')),
        'date': row.get('date'),
        'from': row.get('from'),
        'senderDomain': domain_of(str(row.get('from') or '')),
        'subject': row.get('subject'),
        'snippet': row.get('snippet'),
        'partner': partner,
        'signalType': signal_type,
        'confidence': confidence,
        'requiresHumanReview': requires_review,
        'coveredByExistingTriage': covered_by_triage,
        'alertable': bool(requires_review and not covered_by_triage),
        'policy': dict(watchlist.get('policy') or {}),
        'classification': row.get('classification') or {},
        'observedAt': now_iso(),
    }


def collect_partner_watch_signals(rows: list[dict[str, Any]], watchlist: dict[str, Any]) -> list[dict[str, Any]]:
    signals = []
    for row in rows:
        if not isinstance(row, dict) or not row.get('id') or row.get('error'):
            continue
        signal = partner_watch_signal(row, watchlist)
        if signal:
            signals.append(signal)
    return signals


def markdown_partner_watch(payload: dict[str, Any]) -> str:
    counts = payload.get('counts') or {}
    lines = [
        f"# Partner-program inbound watch — {payload.get('generatedAt')}",
        '',
        f"- Active signals: {counts.get('active', 0)}",
        f"- New signals: {counts.get('new', 0)}",
        f"- Notification-only policy: {str((payload.get('policy') or {}).get('notificationOnly', True)).lower()}",
        '- Guardrails: no link opened, no email sent externally, no Sellsy contact/task, no auto-read.',
        '',
        '## Signals',
    ]
    for item in payload.get('signals', [])[:50]:
        partner = item.get('partner') or {}
        suffix = ' (covered by existing triage)' if item.get('coveredByExistingTriage') else ''
        lines.append(f"- [{item.get('signalType')}] {partner.get('label')} — {item.get('subject')} — {item.get('from')}{suffix}")
    if not payload.get('signals'):
        lines.append('- None')
    return '\n'.join(lines) + '\n'


def persist_partner_watch_signals(items: list[dict[str, Any]], state: dict[str, Any], watchlist: dict[str, Any]) -> dict[str, Any]:
    persisted = set(state.get('partnerWatchPersistedIds') or [])
    new_items = []
    for item in items:
        msg_id = item.get('gmailMessageId') or item.get('id')
        if not msg_id or msg_id in persisted:
            continue
        append_jsonl(PARTNER_WATCH_LEDGER_JSONL, item)
        persisted.add(msg_id)
        new_items.append(item)
    state['partnerWatchPersistedIds'] = list(persisted)[-3000:]
    payload = {
        'generatedAt': now_iso(),
        'capabilityId': 'partner-program-inbound-watch',
        'configVersion': watchlist.get('version'),
        'alertAfter': watchlist.get('alertAfter'),
        'policy': watchlist.get('policy') or {},
        'counts': {
            'active': len(items),
            'new': len(new_items),
            'alertableActive': sum(1 for item in items if item.get('alertable')),
            'coveredByExistingTriage': sum(1 for item in items if item.get('coveredByExistingTriage')),
        },
        'signals': items[:100],
        'newSignals': new_items[:100],
        'updatedBy': 'triage-emails-real',
    }
    write_json(PARTNER_WATCH_LAST_JSON, payload)
    PARTNER_WATCH_LAST_MD.write_text(markdown_partner_watch(payload), encoding='utf-8')
    return {
        'ledgerJsonl': str(PARTNER_WATCH_LEDGER_JSONL),
        'lastJson': str(PARTNER_WATCH_LAST_JSON),
        'lastMd': str(PARTNER_WATCH_LAST_MD),
        'newItems': new_items,
        'counts': payload['counts'],
    }


def is_after_partner_alert_cutoff(item: dict[str, Any], watchlist: dict[str, Any]) -> bool:
    cutoff = parse_dt(str(watchlist.get('alertAfter') or ''))
    item_date = parse_dt(str(item.get('date') or ''))
    return bool(not cutoff or (item_date and item_date >= cutoff))


def notify_partner_watch_signals(access: str, profile: dict[str, Any], new_items: list[dict[str, Any]], state: dict[str, Any], watchlist: dict[str, Any]) -> dict[str, Any]:
    alerted = set(state.get('partnerWatchAlertedIds') or [])
    fresh = [
        item for item in new_items
        if item.get('gmailMessageId') not in alerted and item.get('alertable') and is_after_partner_alert_cutoff(item, watchlist)
    ]
    if not fresh:
        return {'ok': True, 'status': 'no_new_partner_watch_alert', 'freshCount': 0, 'channel': 'none'}
    subject = f"OSS Partner Watch — {len(fresh)} signal(s) partenaire à vérifier"
    lines = [
        f"{len(fresh)} signal(s) partenaire détecté(s) par OSS.",
        '',
        'Pour ce signal notification-only : aucun lien ouvert, aucun email envoyé au partenaire, aucun contact/tâche Sellsy créé et aucun email marqué lu.',
        '',
    ]
    html_items = []
    for item in fresh[:12]:
        partner = item.get('partner') or {}
        label = html.escape(str(partner.get('label') or partner.get('domain') or 'partner'))
        subj = html.escape(str(item.get('subject') or '(sans objet)'))
        url = html.escape(str(item.get('gmailUrl') or ''))
        lines.append(f"- [{item.get('signalType')}] {label}: {item.get('subject')} — {item.get('from')} — {item.get('gmailUrl')}")
        html_items.append(f'<li><strong>{label}</strong> — {subj} <a href="{url}">Ouvrir Gmail</a></li>')
    plain = '\n'.join(lines)
    html_body = '<p>Signal(s) partenaire détecté(s) par OSS. Aucun lien ouvert, email partenaire, contact/tâche Sellsy ou marquage lu n’a été exécuté pour cette voie notification-only.</p><ul>' + ''.join(html_items) + '</ul>'
    recipient = profile.get('emailAddress') or 'thibault@robinswood.io'
    if send_listmonk_notification:
        result = send_listmonk_notification(
            subject=subject, title=subject, summary=f"{len(fresh)} signal(s) partenaire à vérifier",
            details=plain, details_html=html_body, template='alert', to_email=recipient,
            component='triage-emails-real-partner-watch', action_url=fresh[0].get('gmailUrl'),
            action_label='Ouvrir le premier thread Gmail', secondary_action_url='https://oss-agents.rbw.ovh',
            secondary_action_label='Ouvrir OSS Agents',
        )
        if result.get('ok'):
            result['channel'] = 'listmonk'
        else:
            # Politique 0 email en journee : jamais de repli Gmail immediat ; suivi via rapport 08h00 et Hub Orion.
            result = {'ok': True, 'queued': True, 'sent': False, 'channel': 'deferred_orion_hub', 'reason': 'listmonk_deferred_no_gmail_fallback', 'listmonk': result}
    else:
        result = {'ok': True, 'queued': True, 'sent': False, 'channel': 'deferred_orion_hub', 'reason': 'listmonk_unavailable_no_gmail_fallback'}
    if result.get('ok') or result.get('channel') == 'gmail_fallback':
        alerted.update(str(item.get('gmailMessageId')) for item in fresh if item.get('gmailMessageId'))
        state['partnerWatchAlertedIds'] = list(alerted)[-3000:]
        state['lastPartnerWatchAlertAt'] = now_iso()
    result['freshCount'] = len(fresh)
    return result


def should_mark_read(classification: dict[str, Any], sender: str, subject: str, snippet: str, body: str, compact: dict[str, Any] | None = None) -> bool:
    # Partner-program watch is read-only: a watched sender never enters the auto-read path.
    if partner_for_sender(sender, load_partner_watchlist()):
        return False
    text = f'{sender}\n{subject}\n{snippet}\n{body}'.lower()
    # Safety-first: never auto-read anything that looks like a human reply, client/prospect/partner signal,
    # question, finance/client/campaign/AO/doc/meeting follow-up, or critical notification.
    if classification.get('isCritical') or classification.get('questionOrRequest'):
        return False
    if has_relationship_signal(classification, sender, subject, snippet, body, compact):
        return False
    # Only explicit low-value system/noise mail can be auto-read. Ambiguous "other/low" mail stays unread.
    explicit_noise = classification.get('isNoise') or any(k in text for k in NOISE_TERMS)
    return bool(explicit_noise and sender_looks_system(sender) and not any(k in text for k in CRITICAL_TERMS))


def triage_recent_inbox(access: str, triaged: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], list[str]]:
    rows: list[dict[str, Any]] = []
    urgent_items: list[dict[str, Any]] = []
    counts: dict[str, int] = {k: 0 for k in ['urgent', 'finance', 'client', 'ao', 'campaign', 'docs', 'automation', 'meeting', 'other']}
    blocking_reasons: list[str] = []
    for item in gmail_list(access, TRIAGE_QUERY, max_results=80):
        already_triaged = item['id'] in triaged
        try:
            compact = compact_message(gmail_get(access, item['id'], fmt='full'), 'triage')
        except Exception as exc:
            rows.append({'id': item.get('id'), 'alreadyTriaged': already_triaged, 'error': f'{type(exc).__name__}: {exc}'})
            blocking_reasons.append('gmail_get_errors')
            continue
        cls = compact['classification']
        category = str(cls.get('category') or 'other')
        counts.setdefault(category, 0)
        counts[category] += 1
        actionable = is_actionable_message(compact)
        row = {
            'id': compact['id'],
            'threadId': compact['threadId'],
            'subject': compact['subject'],
            'from': compact['from'],
            'to': compact['to'],
            'cc': compact.get('cc'),
            'date': compact['date'],
            'labelIds': compact.get('labelIds', []),
            'alreadyTriaged': already_triaged,
            'category': category,
            'classification': cls,
            'snippet': compact['snippet'],
            'bodyPreview': compact['bodyPreview'][:1200],
            'attachments': compact['attachments'],
            'messageIdHeader': compact.get('messageIdHeader'),
            'inReplyTo': compact.get('inReplyTo'),
            'references': compact.get('references'),
            'actionable': actionable,
            'recommendedAction': {
                'actionType': cls.get('actionType'),
                'ownerAgent': cls.get('ownerAgent'),
                'confidence': cls.get('confidence'),
            },
        }
        if 'UNREAD' in (compact.get('labelIds') or []) and should_mark_read(cls, compact['from'], compact['subject'], compact['snippet'], compact['bodyPreview'], compact):
            try:
                gmail_mark_read(access, item['id'])
                row['markedRead'] = True
            except Exception as exc:
                row['markReadError'] = str(exc)
                blocking_reasons.append('mark_read_errors')
        else:
            row['markedRead'] = False
        if actionable:
            urgent_items.append(row)
        rows.append(row)
    return rows, urgent_items, counts, sorted(set(blocking_reasons))

def gmail_thread_url(thread_id: str | None, msg_id: str | None = None) -> str:
    target = thread_id or msg_id or ''
    return f'https://mail.google.com/mail/u/0/#inbox/{target}' if target else 'https://mail.google.com/mail/u/0/#inbox'


def infer_campaign_from_outbound(row: dict[str, Any]) -> str | None:
    if row.get('campaignId'):
        return str(row.get('campaignId'))
    queue = str(row.get('queue') or '').lower()
    if queue == 'abm':
        return 'abm-outreach'
    if queue == 'prescriber':
        return 'prescriber-network'
    return queue or None


def load_outbound_reply_index() -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    if not OUTBOUND_MAILER_LEDGER.exists():
        return index
    try:
        lines = OUTBOUND_MAILER_LEDGER.read_text(encoding='utf-8', errors='ignore').splitlines()
    except Exception:
        return index
    for line in lines:
        if not line.strip().startswith('{'):
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict) or row.get('status') != 'sent':
            continue
        campaign_id = infer_campaign_from_outbound(row)
        payload = {
            'campaignId': campaign_id,
            'campaign_id': campaign_id,
            'campaignAttributionSource': 'autonomous-audited-outbound-mailer-ledger',
            'campaignAttributionStatus': 'attributed' if campaign_id else 'attribution_missing',
            'queue': row.get('queue'),
            'outboundQueue': row.get('queue'),
            'outboundItemId': row.get('itemId'),
            'outboundDedupeKey': row.get('dedupeKey'),
            'outboundGmailMessageId': row.get('gmailMessageId'),
            'outboundGmailThreadId': row.get('gmailThreadId'),
            'outboundRecipientDomain': row.get('recipientDomain'),
            'outboundTarget': row.get('target'),
            'outboundSentAt': row.get('generatedAt') or row.get('timestamp'),
        }
        for key in (row.get('gmailThreadId'), row.get('gmailMessageId'), row.get('dedupeKey')):
            if key:
                index[str(key)] = payload
    return index


def outbound_attribution_for_reply(row: dict[str, Any]) -> dict[str, Any]:
    index = load_outbound_reply_index()
    for key in (row.get('threadId'), row.get('id'), row.get('gmailMessageId')):
        if key and str(key) in index:
            return dict(index[str(key)])
    return {
        'campaignAttributionStatus': 'attribution_missing',
        'campaignAttributionSource': 'no_outbound_ledger_match',
        'outboundGmailThreadId': None,
        'outboundGmailMessageId': None,
    }


def response_entry(row: dict[str, Any]) -> dict[str, Any]:
    rec = row.get('recommendedAction') or {}
    cls = row.get('classification') or {}
    attribution = outbound_attribution_for_reply(row)
    entry = {
        'id': row.get('id'),
        'gmailMessageId': row.get('id'),
        'threadId': row.get('threadId'),
        'gmailUrl': gmail_thread_url(row.get('threadId'), row.get('id')),
        'date': row.get('date'),
        'from': row.get('from'),
        'to': row.get('to'),
        'cc': row.get('cc'),
        'subject': row.get('subject'),
        'response_text': row.get('bodyPreview') or row.get('snippet') or '',
        'snippet': row.get('snippet'),
        'category': row.get('category'),
        'actionType': rec.get('actionType'),
        'ownerAgent': rec.get('ownerAgent'),
        'confidence': rec.get('confidence'),
        'classification': cls,
        'attachments': row.get('attachments') or [],
        'source': 'gmail-triage',
        'createdAt': now_iso(),
    }
    entry.update({k: v for k, v in attribution.items() if v not in (None, '', [])})
    return entry


def markdown_quarantine(items: list[dict[str, Any]]) -> str:
    lines = [f"# Inbound email reply quarantine — {now_iso()}", '', f'- Quarantined this run: {len(items)}', '', '## Items']
    for row in items[:50]:
        lines.append(f"- {row.get('gmailMessageId')}: {row.get('subject')} — {row.get('from')} ({row.get('reason')})")
        if row.get('sellsyTaskId'):
            lines.append(f"  - Sellsy task already existed: {row.get('sellsyTaskId')}")
    if not items:
        lines.append('- None')
    return '\n'.join(lines) + '\n'


def upsert_response_log(items: list[dict[str, Any]], observed_items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    payload = read_json(RESPONSE_LOG, {'responses': []})
    existing = payload if isinstance(payload, list) else payload.get('responses', []) if isinstance(payload, dict) else []
    current_keys = {str(row.get('id')) for row in items if row.get('id')}
    observed_keys = {str(row.get('id')) for row in (observed_items or []) if row.get('id')}
    sellsy_state = read_json(SELLSY_SYNC_STATE, {'taskByMessageId': {}})
    sellsy_by_id = sellsy_state.get('taskByMessageId', {}) if isinstance(sellsy_state, dict) else {}
    by_id = {}
    quarantined = []
    for r in existing:
        if not isinstance(r, dict):
            continue
        key = str(r.get('gmailMessageId') or r.get('id'))
        # Quarantine only messages observed in this run and reclassified as non-actionable.
        # Never remove durable history simply because an old reply fell outside the latest Gmail scan window.
        if r.get('source') == 'gmail-triage' and key in observed_keys and key not in current_keys:
            sellsy_entry = sellsy_by_id.get(key) if isinstance(sellsy_by_id, dict) else None
            q = {
                'quarantinedAt': now_iso(),
                'reason': 'no_longer_actionable_after_current_filter',
                'gmailMessageId': key,
                'threadId': r.get('threadId'),
                'gmailUrl': r.get('gmailUrl'),
                'date': r.get('date'),
                'from': r.get('from'),
                'subject': r.get('subject'),
                'category': r.get('category'),
                'actionType': r.get('actionType'),
                'confidence': r.get('confidence'),
                'sellsyTaskId': sellsy_entry.get('taskId') if isinstance(sellsy_entry, dict) else None,
                'sellsyStateReason': sellsy_entry.get('reason') if isinstance(sellsy_entry, dict) else None,
            }
            append_jsonl(INBOUND_QUARANTINE_JSONL, q)
            quarantined.append(q)
            continue
        by_id[key] = r
    new_count = 0
    for row in items:
        entry = response_entry(row)
        key = str(entry.get('gmailMessageId') or entry.get('id'))
        previous = by_id.get(key)
        if previous:
            previous.update({k: v for k, v in entry.items() if v not in (None, '', [])})
            previous['updatedAt'] = now_iso()
        else:
            by_id[key] = entry
            new_count += 1
    rows = sorted(by_id.values(), key=lambda r: str(r.get('date') or r.get('createdAt') or ''), reverse=True)[:1000]
    write_json(RESPONSE_LOG, {'updatedAt': now_iso(), 'source': 'triage-emails-real', 'responses': rows})
    write_json(INBOUND_QUARANTINE_LAST_JSON, {
        'generatedAt': now_iso(),
        'capabilityId': 'inbound-email-reply-quarantine',
        'count': len(quarantined),
        'items': quarantined,
        'artifacts': {'quarantineJsonl': str(INBOUND_QUARANTINE_JSONL), 'responseLog': str(RESPONSE_LOG), 'sellsySyncState': str(SELLSY_SYNC_STATE)},
    })
    INBOUND_QUARANTINE_LAST_MD.write_text(markdown_quarantine(quarantined), encoding='utf-8')
    return {'path': str(RESPONSE_LOG), 'totalResponses': len(rows), 'newResponses': new_count, 'quarantinedResponses': len(quarantined), 'quarantineJsonl': str(INBOUND_QUARANTINE_JSONL), 'quarantineLastJson': str(INBOUND_QUARANTINE_LAST_JSON), 'quarantineLastMd': str(INBOUND_QUARANTINE_LAST_MD)}


def append_new_inbound_ledger(items: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    persisted = set(state.get('persistedReplyIds') or [])
    new_entries = []
    for row in items:
        msg_id = row.get('id')
        if not msg_id or msg_id in persisted:
            continue
        entry = response_entry(row)
        append_jsonl(INBOUND_LEDGER_JSONL, entry)
        persisted.add(msg_id)
        new_entries.append(entry)
    state['persistedReplyIds'] = list(persisted)[-3000:]
    write_json(INBOUND_LAST_JSON, {
        'generatedAt': now_iso(),
        'capabilityId': 'inbound-email-replies',
        'count': len(items),
        'newCount': len(new_entries),
        'items': [response_entry(r) for r in items[:80]],
        'newItems': new_entries[:80],
        'artifacts': {'ledgerJsonl': str(INBOUND_LEDGER_JSONL), 'responseLog': str(RESPONSE_LOG)},
    })
    INBOUND_LAST_MD.write_text(markdown_inbound(items, new_entries), encoding='utf-8')
    return {'ledgerJsonl': str(INBOUND_LEDGER_JSONL), 'lastJson': str(INBOUND_LAST_JSON), 'lastMd': str(INBOUND_LAST_MD), 'newEntries': len(new_entries)}


def markdown_inbound(items: list[dict[str, Any]], new_entries: list[dict[str, Any]]) -> str:
    lines = [f"# Inbound actionable email replies — {now_iso()}", '', f'- Actionable currently in inbox: {len(items)}', f'- Newly persisted: {len(new_entries)}', '', '## Items']
    for row in items[:25]:
        rec = row.get('recommendedAction') or {}
        lines.append(f"- [{row.get('category')}] {row.get('subject')} — {row.get('from')} → {rec.get('ownerAgent')} ({rec.get('confidence')})")
        if row.get('threadId'):
            lines.append(f"  - Gmail: {gmail_thread_url(row.get('threadId'), row.get('id'))}")
    if not items:
        lines.append('- None')
    return '\n'.join(lines) + '\n'


def alert_body(items: list[dict[str, Any]]) -> tuple[str, str]:
    lines = [
        f"{len(items)} email(s) entrant(s) actionnable(s) détecté(s) par OSS.",
        '',
        "Ils sont conservés dans Gmail, persistés dans response-log.json et dans le ledger inbound.",
        '',
    ]
    html_items = []
    for row in items[:12]:
        rec = row.get('recommendedAction') or {}
        url = gmail_thread_url(row.get('threadId'), row.get('id'))
        title = f"[{row.get('category')}] {row.get('subject')}"
        lines.extend([
            f"- {title}",
            f"  From: {row.get('from')}",
            f"  Owner: {rec.get('ownerAgent')} / {rec.get('actionType')} / {rec.get('confidence')}",
            f"  Gmail: {url}",
        ])
        html_items.append(
            f"<li><strong>{html.escape(title)}</strong><br>From: {html.escape(str(row.get('from') or ''))}<br>Owner: {html.escape(str(rec.get('ownerAgent') or ''))} / {html.escape(str(rec.get('actionType') or ''))}<br><a href='{html.escape(url, quote=True)}'>Ouvrir le thread Gmail</a></li>"
        )
    plain = '\n'.join(lines)
    html_body = "<p>Emails entrants actionnables détectés par OSS.</p><ul>" + ''.join(html_items) + "</ul><p>Artifacts: response-log.json + inbound-email-reply-ledger.jsonl.</p>"
    return plain, html_body


def send_gmail_fallback(access: str, own_email: str, to_email: str, subject: str, plain: str, html_body: str) -> dict[str, Any]:
    msg = EmailMessage()
    msg['To'] = to_email
    msg['From'] = own_email
    msg['Subject'] = subject
    msg.set_content(plain)
    msg.add_alternative(html_body, subtype='html')
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    r = requests.post(
        'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
        headers={'Authorization': f'Bearer {access}'},
        json={'raw': raw},
        timeout=30,
    )
    r.raise_for_status()
    payload = r.json()
    payload['channel'] = 'gmail_fallback'
    return payload


def notify_actionable_replies(access: str, profile: dict[str, Any], items: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    alerted = set(state.get('alertedReplyIds') or [])
    fresh = [row for row in items if row.get('id') and row.get('id') not in alerted]
    if not fresh:
        return {'ok': True, 'status': 'no_new_alert', 'freshCount': 0, 'channel': 'none'}
    subject = f"OSS Mail — {len(fresh)} réponse(s) client/prospect/partenaire à traiter"
    plain, html_body = alert_body(fresh)
    recipient = profile.get('emailAddress') or 'thibault@robinswood.io'
    result: dict[str, Any]
    if send_listmonk_notification:
        result = send_listmonk_notification(
            subject=subject,
            title=subject,
            summary=f"{len(fresh)} email(s) entrant(s) actionnable(s) détecté(s)",
            details=plain,
            details_html=html_body,
            template='alert',
            to_email=recipient,
            component='triage-emails-real',
            action_url=gmail_thread_url(fresh[0].get('threadId'), fresh[0].get('id')),
            action_label='Ouvrir le premier thread Gmail',
            secondary_action_url='https://oss-agents.rbw.ovh',
            secondary_action_label='Ouvrir OSS Agents',
        )
        if result.get('ok'):
            result['channel'] = 'listmonk'
        else:
            # Politique 0 email en journee : jamais de repli Gmail immediat ; suivi via rapport 08h00 et Hub Orion.
            result = {'ok': True, 'queued': True, 'sent': False, 'channel': 'deferred_orion_hub', 'reason': 'listmonk_deferred_no_gmail_fallback', 'listmonk': result}
    else:
        result = {'ok': True, 'queued': True, 'sent': False, 'channel': 'deferred_orion_hub', 'reason': 'listmonk_unavailable_no_gmail_fallback'}
    if result.get('ok') or result.get('channel') == 'gmail_fallback':
        alerted.update(row['id'] for row in fresh if row.get('id'))
        state['alertedReplyIds'] = list(alerted)[-3000:]
        state['lastActionableAlertAt'] = now_iso()
    result['freshCount'] = len(fresh)
    return result


def markdown_triage(report: dict[str, Any]) -> str:
    lines = [
        f"# Email Triage — {report['generatedAt']}",
        '',
        f"- Status: {report['status']}",
        f"- Summary: {report['summary']}",
        f"- Gmail audit: {report['artifacts'].get('gmailAuditJson')}",
        '',
        '## Counts',
    ]
    for key, value in report.get('counts', {}).items():
        lines.append(f'- {key}: {value}')
    lines += ['', '## Next actions']
    for r in report.get('urgentItems', [])[:15]:
        rec = r.get('recommendedAction') or {}
        lines.append(f"- {r.get('category')}: {r.get('subject')} -> {rec.get('ownerAgent')} / {rec.get('actionType')}")
    if not report.get('urgentItems'):
        lines.append('- None')
    return '\n'.join(lines) + '\n'


def main() -> None:
    state = read_json(STATE_PATH, {'triagedIds': []})
    triaged = set(state.get('triagedIds', []))
    access = gmail_access()
    profile = gmail_profile(access)
    audit = write_audit_report(access, profile)
    rows, urgent_items, counts, blocking_reasons = triage_recent_inbox(access, triaged)
    response_log_result = upsert_response_log(urgent_items, rows)
    inbound_ledger_result = append_new_inbound_ledger(urgent_items, state)
    partner_watchlist = load_partner_watchlist()
    partner_watch_items = collect_partner_watch_signals(rows, partner_watchlist)
    partner_watch_result = persist_partner_watch_signals(partner_watch_items, state, partner_watchlist)
    partner_watch_alert_result = notify_partner_watch_signals(access, profile, partner_watch_result['newItems'], state, partner_watchlist) if partner_watchlist.get('enabled') else {'ok': True, 'status': 'partner_watch_disabled', 'freshCount': 0}
    # Operator-authorized invoice reminders & PDF forwarding: separate state and dedupe ledger.
    try:
        from supplier_invoice_routing import process as process_supplier_invoices
        supplier_invoice_result = process_supplier_invoices(access, profile, sys.modules[__name__])
    except Exception as exc:
        supplier_invoice_result = {
            'ok': False, 'status': 'degraded', 'counts': {'sent': 0, 'forwarded': 0},
            'errorType': type(exc).__name__, 'reason': str(exc)[:180],
        }
    if not supplier_invoice_result.get('ok'):
        blocking_reasons.append('supplier_invoice_routing_failed')
    try:
        from triage_inbox_hygiene_and_bridge import run_hygiene_and_bridge
        hygiene_bridge_result = run_hygiene_and_bridge(access, sys.modules[__name__])
    except Exception as exc:
        hygiene_bridge_result = {'counts': {}, 'handledIds': [], 'errors': [f'{type(exc).__name__}: {exc}']}
        blocking_reasons.append('hygiene_bridge_failed')

    handled_by_bridge = set(hygiene_bridge_result.get('handledIds') or [])
    alert_items = [row for row in urgent_items if row.get('id') not in handled_by_bridge]
    alert_result = notify_actionable_replies(access, profile, alert_items, state) if alert_items else {'ok': True, 'status': 'no_actionable_items', 'freshCount': 0}
    if alert_items and not alert_result.get('ok') and alert_result.get('channel') == 'failed':
        blocking_reasons.append('actionable_reply_alert_failed')
    if partner_watch_alert_result.get('channel') == 'failed':
        blocking_reasons.append('partner_watch_alert_failed')

    report = {
        'generatedAt': now_iso(),
        'contractVersion': 'standard-v2-fullbody-action-extraction',
        'capabilityId': 'triage-emails-multi-sources-master',
        'ok': not blocking_reasons,
        'status': 'degraded' if blocking_reasons else ('processed' if rows else 'no_change'),
        'summary': (
            f"Processed {len(rows)} inbox emails; audit received={audit['counts']['received']} sent={audit['counts']['sent']} "
            f"correlated={audit['counts']['correlatedThreads']} actionable_inbox={len(urgent_items)} new_persisted={inbound_ledger_result['newEntries']} alerts={alert_result.get('freshCount', 0)}"
        ),
        'counts': {
            'processed': len(rows),
            **counts,
            'urgentItems': len(urgent_items),
            'actionableInboxItems': len(urgent_items),
            'newPersistedReplies': inbound_ledger_result['newEntries'],
            'responseLogTotal': response_log_result['totalResponses'],
            'quarantinedReplies': response_log_result.get('quarantinedResponses', 0),
            'alertsSent': alert_result.get('freshCount', 0),
            'auditReceived': audit['counts']['received'],
            'auditSent': audit['counts']['sent'],
            'auditCorrelatedThreads': audit['counts']['correlatedThreads'],
            'auditReceivedActionCandidates': audit['counts']['receivedActionCandidates'],
            'auditSentActionCandidates': audit['counts']['sentActionCandidates'],
            'supplierInvoicesDetected': supplier_invoice_result.get('counts', {}).get('detected', 0),
            'supplierInvoiceRepliesSent': supplier_invoice_result.get('counts', {}).get('sent', 0),
            'supplierInvoiceForwarded': supplier_invoice_result.get('counts', {}).get('forwarded', 0),
            'hygieneArchivedInbox': hygiene_bridge_result.get('counts', {}).get('inboxArchivedAndRead', 0),
            'hygieneClearedNonInbox': hygiene_bridge_result.get('counts', {}).get('nonInboxClearedUnread', 0),
            'partnerWatchSignals': partner_watch_result['counts']['active'],
            'partnerWatchNewSignals': partner_watch_result['counts']['new'],
            'partnerWatchCoveredByExistingTriage': partner_watch_result['counts']['coveredByExistingTriage'],
            'partnerWatchAlerts': partner_watch_alert_result.get('freshCount', 0),
        },
        'blockingReasons': blocking_reasons,
        'supplierInvoiceRouting': supplier_invoice_result,
        'hygieneBridge': {k: v for k, v in hygiene_bridge_result.items() if k != 'handledIds'},
        'artifacts': {
            'reportJson': str(REPORT_JSON),
            'reportMd': str(REPORT_MD),
            'statePath': str(STATE_PATH),
            'gmailAuditJson': str(GMAIL_AUDIT_JSON),
            'gmailAuditMd': str(GMAIL_AUDIT_MD),
            'inboundLedgerJsonl': str(INBOUND_LEDGER_JSONL),
            'inboundRepliesJson': str(INBOUND_LAST_JSON),
            'inboundRepliesMd': str(INBOUND_LAST_MD),
            'responseLog': str(RESPONSE_LOG),
            'partnerWatchLedgerJsonl': str(PARTNER_WATCH_LEDGER_JSONL),
            'partnerWatchLastJson': str(PARTNER_WATCH_LAST_JSON),
            'partnerWatchLastMd': str(PARTNER_WATCH_LAST_MD),
            'inboundQuarantineJsonl': str(INBOUND_QUARANTINE_JSONL),
            'inboundQuarantineLastJson': str(INBOUND_QUARANTINE_LAST_JSON),
            'inboundQuarantineLastMd': str(INBOUND_QUARANTINE_LAST_MD),
        },
        'checks': {
            'stateExists': STATE_PATH.exists(),
            'controlLogExists': CONTROL_LOG.exists(),
            'urgentItems': len(urgent_items),
            'actionableInboxItems': len(urgent_items),
            'newPersistedReplies': inbound_ledger_result['newEntries'],
            'responseLogTotal': response_log_result['totalResponses'],
            'quarantinedReplies': response_log_result.get('quarantinedResponses', 0),
            'alertsSent': alert_result.get('freshCount', 0),
            'gmailProfileEmail': profile.get('emailAddress'),
            'fullBodyExtraction': True,
            'recentAuditEnabled': True,
            'safeAutoReadPolicy': 'explicit_system_noise_only',
            'responseLogUpdated': True,
            'actionableAlert': alert_result,
        },
        'messagesProcessed': rows,
        'urgentItems': urgent_items[:25],
        'actionableItems': urgent_items[:50],
        'responseLog': response_log_result,
        'inboundLedger': inbound_ledger_result,
        'alertResult': alert_result,
        'partnerWatch': {
            'configVersion': partner_watchlist.get('version'),
            'policy': partner_watchlist.get('policy') or {},
            'signals': partner_watch_items[:50],
            'result': {k: v for k, v in partner_watch_result.items() if k != 'newItems'},
            'alertResult': partner_watch_alert_result,
        },
        'updatedBy': 'triage-emails-real',
    }
    write_json(REPORT_JSON, report)
    REPORT_MD.write_text(markdown_triage(report), encoding='utf-8')

    state.update({
        'lastRunAt': report['generatedAt'],
        'triagedIds': list(triaged.union({r['id'] for r in rows if r.get('id')}))[-1000:],
        'lastRunSummary': report['summary'],
        'counts': counts,
        'urgentItems': urgent_items[:25],
        'actionableItems': urgent_items[:50],
        'responseLog': response_log_result,
        'inboundLedger': inbound_ledger_result,
        'alertResult': alert_result,
        'partnerWatch': {
            'configVersion': partner_watchlist.get('version'),
            'counts': partner_watch_result['counts'],
            'alertResult': partner_watch_alert_result,
        },
        'lastGmailAuditAt': audit['generatedAt'],
        'lastGmailAuditCounts': audit['counts'],
        'updatedAt': report['generatedAt'],
    })
    write_json(STATE_PATH, state)
    append_jsonl(CONTROL_LOG, {
        'timestamp': report['generatedAt'],
        'action': 'triage-emails-multi-sources-master',
        'details': {
            'processed': len(rows),
            'counts': report['counts'],
            'urgentItems': len(urgent_items),
            'actionableInboxItems': len(urgent_items),
            'newPersistedReplies': inbound_ledger_result['newEntries'],
            'responseLogTotal': response_log_result['totalResponses'],
            'alertsSent': alert_result.get('freshCount', 0),
            'partnerWatchSignals': partner_watch_result['counts']['active'],
            'partnerWatchAlerts': partner_watch_alert_result.get('freshCount', 0),
            'reportJson': str(REPORT_JSON),
            'reportMd': str(REPORT_MD),
            'gmailAuditJson': str(GMAIL_AUDIT_JSON),
            'gmailAuditMd': str(GMAIL_AUDIT_MD),
            'gmailRecentAudit': audit['counts'],
        },
        'summary': report['summary'],
    })
    print(json.dumps({
        'generatedAt': report['generatedAt'],
        'processed': len(rows),
        'counts': report['counts'],
        'summary': report['summary'],
        'artifacts': report['artifacts'],
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()