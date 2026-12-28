"""Sovereign email reader + approved Gmail write facade.

By default (``RBW_ALLOW_LEGACY_GMAIL_READ=0``), all reads go exclusively through
``RbwSovereignDataClient`` (PG19 / Orion ``:4103``) with zero direct Gmail API reads.
Approved outbound writes delegate to ``lib.approved_gmail_send``.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import requests

from lib.approved_gmail_send import (
    apply_label as _approved_apply_label,
    create_draft as _approved_create_draft,
    delete_draft as _approved_delete_draft,
    ensure_labels as _approved_ensure_labels,
    send_approved as _approved_send_approved,
    update_draft as _approved_update_draft,
)
from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError

GMAIL_BASE = 'https://gmail.googleapis.com/gmail/v1/users/me'
CREDS_PATH = Path('/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json')
TOKENS_PATH = Path('/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json')
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


def legacy_gmail_read_enabled() -> bool:
    return os.environ.get('RBW_ALLOW_LEGACY_GMAIL_READ', '0').strip().lower() in {'1', 'true', 'yes'}


def _artifact_to_gmail_message(row: dict[str, object]) -> dict[str, object]:
    meta_raw = row.get('metadata_json') if isinstance(row.get('metadata_json'), dict) else row.get('metadata')
    meta: dict[str, object] = {str(k): v for k, v in meta_raw.items()} if isinstance(meta_raw, dict) else {}
    ext_id = str(row.get('external_id') or row.get('externalId') or row.get('id') or '')
    thread_id = str(row.get('parent_external_id') or row.get('parentExternalId') or meta.get('threadId') or ext_id)
    title = str(row.get('title') or meta.get('subject') or '')
    snippet = str(row.get('snippet') or '')
    full_text = str(row.get('full_text') or row.get('fullText') or snippet)
    updated_at = str(row.get('source_updated_at') or row.get('sourceUpdatedAt') or '')
    internal_ms = '0'
    if updated_at:
        try:
            internal_ms = str(int(datetime.fromisoformat(updated_at.replace('Z', '+00:00')).timestamp() * 1000))
        except ValueError:
            internal_ms = '0'
    headers = [
        {'name': 'Subject', 'value': title},
        {'name': 'From', 'value': str(meta.get('from') or meta.get('sender') or row.get('owner_actor_email') or '')},
        {'name': 'To', 'value': str(meta.get('to') or '')},
        {'name': 'Cc', 'value': str(meta.get('cc') or '')},
        {'name': 'Date', 'value': str(meta.get('date') or updated_at)},
        {'name': 'Message-ID', 'value': str(meta.get('messageIdHeader') or f'<{ext_id}@sovereign.local>')},
    ]
    encoded_body = base64.urlsafe_b64encode(full_text.encode('utf-8')).decode('ascii') if full_text else ''
    parts: list[dict[str, object]] = []
    if encoded_body:
        parts.append({'mimeType': 'text/plain', 'body': {'data': encoded_body, 'size': len(full_text.encode('utf-8'))}})
    raw_atts = meta.get('attachments')
    if isinstance(raw_atts, list):
        for att in raw_atts:
            if isinstance(att, dict) and att.get('filename'):
                parts.append({
                    'filename': str(att['filename']),
                    'mimeType': str(att.get('mimeType') or 'application/octet-stream'),
                    'body': {'attachmentId': str(att.get('attachmentId') or ''), 'size': int(str(att.get('size') or 0))},
                })
    raw_labels = meta.get('labelIds')
    label_ids = [str(x) for x in raw_labels] if isinstance(raw_labels, list) else ['INBOX']
    return {
        'id': ext_id,
        'threadId': thread_id,
        'labelIds': label_ids,
        'snippet': snippet,
        'internalDate': internal_ms,
        'payload': {'mimeType': 'multipart/mixed', 'headers': headers, 'parts': parts},
    }


def refresh_gmail_access_token(creds_path: Path = CREDS_PATH, tokens_path: Path = TOKENS_PATH) -> str:
    creds = json.loads(creds_path.read_text(encoding='utf-8'))
    tokens = json.loads(tokens_path.read_text(encoding='utf-8'))
    installed = creds.get('installed') or creds.get('web') or creds
    resp = requests.post(
        installed.get('token_uri', 'https://oauth2.googleapis.com/token'),
        data={
            'client_id': installed['client_id'],
            'client_secret': installed['client_secret'],
            'refresh_token': tokens['refresh_token'],
            'grant_type': 'refresh_token',
        },
        timeout=20,
    )
    resp.raise_for_status()
    return str(resp.json()['access_token'])


def _hdr(access: str) -> dict[str, str]:
    return {'Authorization': f'Bearer {access}'}


def _msg_headers(msg: dict[str, object]) -> dict[str, str]:
    out: dict[str, str] = {}
    payload = msg.get('payload')
    hdrs = payload.get('headers') if isinstance(payload, dict) else None
    if isinstance(hdrs, list):
        for item in hdrs:
            if isinstance(item, dict):
                name = str(item.get('name') or '').lower()
                if name:
                    out[name] = str(item.get('value') or '')
    return out


def list_messages(access: str, query: str, max_results: int = 80) -> list[dict[str, object]]:
    if not legacy_gmail_read_enabled():
        client = RbwSovereignDataClient()
        try:
            rows = client.list_email_artifacts(provider_slug='gmail', limit=max_results)
        except SovereignDataError:
            return []
        refs: list[dict[str, object]] = []
        for r in rows:
            ext = r.get('external_id') or r.get('externalId') or r.get('id')
            if ext:
                refs.append({'id': str(ext), 'threadId': str(r.get('parent_external_id') or r.get('parentExternalId') or '')})
        return refs[:max_results]
    items: list[dict[str, object]] = []
    page_token: str | None = None
    while len(items) < max_results:
        params: dict[str, str | int] = {'q': query, 'maxResults': min(100, max_results - len(items))}
        if page_token:
            params['pageToken'] = page_token
        resp = requests.get(f'{GMAIL_BASE}/messages', headers=_hdr(access), params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        for m in data.get('messages') or []:
            if isinstance(m, dict):
                items.append({str(k): v for k, v in m.items()})
        page_token = str(data['nextPageToken']) if data.get('nextPageToken') else None
        if not page_token:
            break
    return items[:max_results]


def get_message(access: str, message_id: str, fmt: str = 'full') -> dict[str, object]:
    if not legacy_gmail_read_enabled():
        client = RbwSovereignDataClient()
        try:
            rows = client.list_email_artifacts(provider_slug='gmail', limit=200)
        except SovereignDataError:
            return {'id': message_id, 'threadId': message_id, 'labelIds': [], 'snippet': '', 'payload': {'headers': [], 'parts': []}}
        for row in rows:
            if str(row.get('external_id') or row.get('externalId') or row.get('id') or '') == message_id:
                return _artifact_to_gmail_message(row)
        return {'id': message_id, 'threadId': message_id, 'labelIds': [], 'snippet': '', 'payload': {'headers': [], 'parts': []}}
    resp = requests.get(f'{GMAIL_BASE}/messages/{message_id}', headers=_hdr(access), params={'format': fmt}, timeout=20)
    resp.raise_for_status()
    decoded = resp.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def get_thread(access: str, thread_id: str, fmt: str = 'full') -> dict[str, object]:
    if not legacy_gmail_read_enabled():
        client = RbwSovereignDataClient()
        try:
            rows = client.list_email_artifacts(provider_slug='gmail', limit=200)
        except SovereignDataError:
            return {'id': thread_id, 'messages': []}
        messages = [
            _artifact_to_gmail_message(row)
            for row in rows
            if str(row.get('parent_external_id') or row.get('parentExternalId') or row.get('external_id') or '') == thread_id
        ]
        return {'id': thread_id, 'messages': messages}
    resp = requests.get(f'{GMAIL_BASE}/threads/{thread_id}', headers=_hdr(access), params={'format': fmt}, timeout=20)
    resp.raise_for_status()
    decoded = resp.json()
    return {str(k): v for k, v in decoded.items()} if isinstance(decoded, dict) else {}


def extract_plain_body(payload: dict[str, object]) -> str:
    parts: list[str] = []

    def walk(node: dict[str, object]) -> None:
        mime = str(node.get('mimeType') or '').lower()
        body_raw = node.get('body')
        body = body_raw if isinstance(body_raw, dict) else {}
        if mime == 'text/plain' and body.get('data'):
            raw = str(body['data'])
            pad = raw + '=' * (-len(raw) % 4)
            parts.append(base64.urlsafe_b64decode(pad).decode('utf-8', errors='replace'))
        children = node.get('parts')
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    walk({str(k): v for k, v in child.items()})

    walk(payload)
    return '\n'.join(parts).strip()


def extract_attachments_meta(payload: dict[str, object]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []

    def walk(node: dict[str, object]) -> None:
        fname = str(node.get('filename') or '').strip()
        body_raw = node.get('body')
        body = body_raw if isinstance(body_raw, dict) else {}
        if fname:
            items.append({
                'filename': fname[:120],
                'mimeType': str(node.get('mimeType') or '').lower(),
                'attachmentId': str(body.get('attachmentId') or ''),
                'size': int(str(body.get('size') or 0)),
                'inlineData': str(body.get('data') or '') if not body.get('attachmentId') and body.get('data') else '',
            })
        children = node.get('parts')
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    walk({str(k): v for k, v in child.items()})

    walk(payload)
    return items[:12]


def extract_attachment_names(payload: dict[str, object]) -> list[str]:
    return [str(m['filename']) for m in extract_attachments_meta(payload)]


def fetch_attachment_bytes(access: str, message_id: str, attachment_id: str, max_bytes: int = MAX_ATTACHMENT_BYTES) -> bytes:
    if not attachment_id or not legacy_gmail_read_enabled():
        return b''
    resp = requests.get(
        f'{GMAIL_BASE}/messages/{message_id}/attachments/{attachment_id}',
        headers=_hdr(access),
        timeout=25,
    )
    resp.raise_for_status()
    raw = str(resp.json().get('data') or '')
    if not raw or int(len(raw) * 0.75) > max_bytes:
        return b''
    pad = raw + '=' * (-len(raw) % 4)
    decoded = base64.urlsafe_b64decode(pad)
    return decoded if len(decoded) <= max_bytes else b''


def list_sent_messages_to(
    access: str,
    recipient_email: str,
    domain: str = '',
    max_results: int = 5,
) -> list[dict[str, object]]:
    seen_ids: set[str] = set()
    candidates: list[dict[str, object]] = []
    rec = (recipient_email or '').strip().lower()
    dom = (domain or '').strip().lower()
    queries: list[str] = []
    if rec and '@' in rec:
        queries.append(f'in:sent to:{rec}')
    if dom and dom not in {'gmail.com', 'outlook.com', 'hotmail.com', 'yahoo.com', 'icloud.com', 'orange.fr', 'wanadoo.fr', 'free.fr', 'laposte.net'}:
        queries.append(f'in:sent to:*@{dom}')
    for q in queries:
        if len(candidates) >= max_results:
            break
        try:
            refs = list_messages(access, q, max_results=max_results)
        except Exception:
            continue
        for ref in refs:
            mid = str(ref.get('id') or '')
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            try:
                full = get_message(access, mid, fmt='full')
                hdrs = _msg_headers(full)
                payload_raw = full.get('payload')
                body = extract_plain_body(payload_raw if isinstance(payload_raw, dict) else {})
                excerpt = body.split('\n>', 1)[0][:600].strip()
                candidates.append({
                    'id': mid,
                    'date': hdrs.get('date', ''),
                    'to': hdrs.get('to', ''),
                    'subject': hdrs.get('subject', '')[:120],
                    'bodyExcerpt': excerpt,
                    'exactMatch': bool(rec and rec in hdrs.get('to', '').lower()),
                })
            except Exception:
                continue
            if len(candidates) >= max_results:
                break
        if len(candidates) >= 2:
            break
    return candidates[:max_results]


def ensure_orion_labels(access: str, label_names: dict[str, str]) -> dict[str, str]:
    return _approved_ensure_labels(access, label_names)


def apply_labels_and_archive(access: str, message_id: str, add_label_ids: list[str], archive_and_read: bool) -> None:
    _approved_apply_label(access, message_id, add_label_ids, archive_and_read=archive_and_read)


def build_reply_mime(
    *,
    from_email: str,
    from_name: str,
    to_email: str,
    cc_email: str | None,
    subject: str,
    body_text: str,
    in_reply_to: str | None,
    references: str | None,
) -> str:
    msg = EmailMessage()
    msg['From'] = f'{from_name} <{from_email}>'
    msg['To'] = to_email
    if cc_email and cc_email.lower() != to_email.lower() and cc_email.lower() != from_email.lower():
        msg['Cc'] = cc_email
    subj = subject if subject.lower().lstrip().startswith(('re:', 'aw:', 'r:', 'sv:', 'antw:')) else f'Re: {subject}'
    msg['Subject'] = subj
    if in_reply_to:
        msg['In-Reply-To'] = in_reply_to
        refs = f'{references} {in_reply_to}'.strip() if references else in_reply_to
        msg['References'] = refs
    msg.set_content(body_text, charset='utf-8')
    return base64.urlsafe_b64encode(msg.as_bytes()).decode('ascii')


def list_existing_drafts_by_thread(access: str) -> dict[str, list[dict[str, str]]]:
    if not legacy_gmail_read_enabled():
        return {}
    by_thread: dict[str, list[dict[str, str]]] = {}
    page_token: str | None = None
    while True:
        params: dict[str, int | str] = {'maxResults': 100}
        if page_token:
            params['pageToken'] = page_token
        resp = requests.get(f'{GMAIL_BASE}/drafts', headers=_hdr(access), params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        for item in data.get('drafts') or []:
            if not isinstance(item, dict):
                continue
            did = str(item.get('id') or '')
            msg_raw = item.get('message')
            msg = msg_raw if isinstance(msg_raw, dict) else {}
            tid = str(msg.get('threadId') or '')
            mid = str(msg.get('id') or '')
            if did and tid:
                by_thread.setdefault(tid, []).append({'draftId': did, 'messageId': mid})
        page_token = str(data['nextPageToken']) if data.get('nextPageToken') else None
        if not page_token:
            break
    return by_thread


def list_existing_draft_thread_ids(access: str) -> dict[str, str]:
    return {tid: rows[0]['draftId'] for tid, rows in list_existing_drafts_by_thread(access).items() if rows}


def create_native_draft(access: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    return _approved_create_draft(access, thread_id=thread_id, raw_b64=raw_b64)


def send_reply_message(access: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    return _approved_send_approved(access, thread_id=thread_id, raw_b64=raw_b64)


def delete_draft(access: str, draft_id: str) -> None:
    _approved_delete_draft(access, draft_id)


def update_native_draft(access: str, draft_id: str, *, thread_id: str, raw_b64: str) -> dict[str, object]:
    return _approved_update_draft(access, draft_id, thread_id=thread_id, raw_b64=raw_b64)
