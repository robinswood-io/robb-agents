"""Read-only multi-source email investigator: Gmail thread, SENT history, PDF/XLSX attachments, shared memory, Work, Sellsy."""
from __future__ import annotations

import base64
import io
import json
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import requests

from lib.inbound_mail_calendar import fetch_available_meeting_slots, is_in_person_requested, is_scheduling_request
from lib.inbound_mail_gmail import (
    extract_attachments_meta,
    extract_plain_body,
    fetch_attachment_bytes,
    get_thread,
    legacy_gmail_read_enabled,
    list_sent_messages_to,
)
from lib.inbound_mail_profiles import thread_last_message_is_own

SHARED_MEMORY_DIR = Path('/srv/rbw-agents-oss/state/shared-memory/projects')
SELLSY_ENV_PATH = Path('/srv/rbw-agents-oss/config/secrets/ao-sellsy.env')
SELLSY_AO_FALLBACK_PATH = Path('/home/craft/.craft-agent/workspaces/my-workspace-2/sellsy-ao-opportunities.json')

PROJECT_MEMORY_ALIASES: dict[str, str] = {
    'saxium': 'jlm-app',
    'jlm': 'jlm-app',
    'cerfrance22': 'cerfrance-22',
    'cerfrance': 'cerfrance-22',
    'atria-surveillance': 'atria',
}

FORWARD_SUBJECT_RE = re.compile(r'^\s*(?:fw|fwd|tr|wg)\s*:', re.I)
FORWARD_BODY_RE = re.compile(
    r'(?:-{4,}\s*(?:Forwarded message|Message transf[eé]r[eé]|Weitergeleitete Nachricht)|D[eé]but du message r[eé]exp[eé]di[eé]|Begin forwarded message)',
    re.I,
)
TU_FR_RE = re.compile(r"\b(?:tu|toi|ton|ta|tes|t'|salut|coucou|bien [àa] toi|peux-tu|as-tu|dis-moi)\b", re.I)
VOUS_FR_RE = re.compile(r'\b(?:vous|votre|vos|madame|monsieur|veuillez|pourriez-vous|cordialement|bien cordialement)\b', re.I)
DU_DE_RE = re.compile(r'\b(?:du|dich|dir|dein|deine|deinem|deinen|hallo|liebe[r]?)\b', re.I)
SIE_DE_RE = re.compile(r'\b(?:Sie|Ihnen|Ihr|Ihre|Ihrem|Ihren|sehr geehrte[r]?)\b')

MAX_XLSX_UNCOMPRESSED_BYTES = 10 * 1024 * 1024
MAX_EXTRACT_CHARS = 3500
_SELLSY_TOKEN_CACHE: dict[str, Any] = {'token': None, 'expiresAt': 0.0}


def is_forwarded_email(subject: str, body_text: str) -> bool:
    if FORWARD_SUBJECT_RE.search(str(subject or '')):
        return True
    return bool(FORWARD_BODY_RE.search(str(body_text or '')[:3000]))


def _extract_pdf_text(raw_bytes: bytes) -> str:
    try:
        from pypdf import PdfReader
    except Exception:
        return ''
    reader = PdfReader(io.BytesIO(raw_bytes))
    chunks: list[str] = []
    total = 0
    for page in reader.pages[:8]:
        try:
            txt = (page.extract_text() or '').strip()
        except Exception:
            continue
        if txt:
            chunks.append(txt)
            total += len(txt)
            if total >= MAX_EXTRACT_CHARS:
                break
    return '\n'.join(chunks)[:MAX_EXTRACT_CHARS]


def _extract_xlsx_text(raw_bytes: bytes) -> str:
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        total_uncompressed = sum(info.file_size for info in zf.infolist())
        if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            return ''
        shared: list[str] = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in root.findall('m:si', ns):
                txt = ''.join(t.text or '' for t in si.findall('.//m:t', ns))
                shared.append(txt)
        sheet_names = sorted(n for n in zf.namelist() if re.match(r'^xl/worksheets/sheet\d+\.xml$', n))[:3]
        lines: list[str] = []
        row_count = 0
        for sname in sheet_names:
            root = ET.fromstring(zf.read(sname))
            lines.append(f'[{sname.split("/")[-1]}]')
            for row in root.findall('.//m:sheetData/m:row', ns):
                cells: list[str] = []
                for cell in row.findall('m:c', ns)[:12]:
                    ctype = cell.attrib.get('t', '')
                    v_el = cell.find('m:v', ns)
                    val = v_el.text if v_el is not None and v_el.text is not None else ''
                    if ctype == 's' and val.isdigit() and int(val) < len(shared):
                        val = shared[int(val)]
                    elif ctype == 'inlineStr':
                        t_el = cell.find('.//m:t', ns)
                        val = t_el.text if t_el is not None and t_el.text else ''
                    if val.strip():
                        cells.append(val.strip()[:80])
                if cells:
                    lines.append(' | '.join(cells))
                    row_count += 1
                if row_count >= 60:
                    break
            if row_count >= 60:
                break
        return '\n'.join(lines)[:MAX_EXTRACT_CHARS]


def extract_attachment_text(filename: str, mime_type: str, raw_bytes: bytes) -> str:
    if not raw_bytes:
        return ''
    fname = (filename or '').lower()
    mime = (mime_type or '').lower()
    try:
        if fname.endswith('.pdf') or 'pdf' in mime:
            return _extract_pdf_text(raw_bytes)
        if fname.endswith('.xlsx') or 'spreadsheetml.sheet' in mime:
            return _extract_xlsx_text(raw_bytes)
        if fname.endswith(('.csv', '.txt', '.md')) or mime.startswith('text/'):
            return raw_bytes.decode('utf-8', errors='replace')[:MAX_EXTRACT_CHARS]
    except Exception:
        return ''
    return ''


def read_project_memory(project_slug: str | None, memory_dir: Path = SHARED_MEMORY_DIR) -> dict[str, Any]:
    if not project_slug:
        return {'available': False, 'slug': None, 'excerpt': '', 'devProdHints': []}
    key = PROJECT_MEMORY_ALIASES.get(project_slug.lower(), project_slug.lower())
    candidates = [memory_dir / f'{key}.md', memory_dir / f'{project_slug.lower()}.md']
    target = next((p for p in candidates if p.exists()), None)
    if not target:
        return {'available': False, 'slug': project_slug, 'excerpt': '', 'devProdHints': []}
    try:
        txt = target.read_text(encoding='utf-8', errors='replace')
    except Exception:
        return {'available': False, 'slug': project_slug, 'excerpt': '', 'devProdHints': []}
    m = re.search(r'(##\s*0\..*?)(?=\n##\s*[1-9]|\Z)', txt, flags=re.S)
    bloc0 = (m.group(1) if m else txt[:2200]).strip()[:2200]
    hints = [ln.strip()[:220] for ln in bloc0.splitlines() if re.search(r'\b(?:DEV|PROD|Production|live|en cours|actif)\b', ln, re.I)][:6]
    return {
        'available': True,
        'slug': project_slug,
        'file': target.name,
        'excerpt': bloc0,
        'devProdHints': hints,
    }


def read_work_project_state(project_slug: str | None, api_key: str | None, base_url: str) -> dict[str, Any]:
    if not project_slug:
        return {'available': False, 'reason': 'no_project_slug'}
    if not api_key:
        return {'available': False, 'reason': 'missing_work_api_key'}
    try:
        r = requests.get(
            f"{base_url.rstrip('/')}/conseil/orion/continuity-status",
            params={'appSlug': project_slug},
            headers={'X-API-Key': api_key, 'Accept': 'application/json'},
            timeout=6,
        )
        if not r.ok:
            return {'available': False, 'reason': f'http_{r.status_code}'}
        data = r.json() if r.content else {}
        return {'available': True, 'appSlug': project_slug, 'summary': str(data)[:800]}
    except Exception as exc:
        return {'available': False, 'reason': type(exc).__name__}


def _load_sellsy_env(env_path: Path = SELLSY_ENV_PATH) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.exists():
        return out
    for raw in env_path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _get_sellsy_token() -> str | None:
    now = time.time()
    if _SELLSY_TOKEN_CACHE.get('token') and float(_SELLSY_TOKEN_CACHE.get('expiresAt', 0)) > now + 60:
        return str(_SELLSY_TOKEN_CACHE['token'])
    env = _load_sellsy_env()
    cid = env.get('SELLSY_CLIENT_ID')
    csec = env.get('SELLSY_CLIENT_SECRET')
    if not cid or not csec:
        return None
    try:
        r = requests.post(
            'https://login.sellsy.com/oauth2/access-tokens',
            json={'grant_type': 'client_credentials', 'client_id': cid, 'client_secret': csec},
            timeout=6,
        )
        if not r.ok:
            return None
        payload = r.json()
        tok = str(payload.get('access_token') or '')
        if not tok:
            return None
        ttl = int(payload.get('expires_in') or 3600)
        _SELLSY_TOKEN_CACHE['token'] = tok
        _SELLSY_TOKEN_CACHE['expiresAt'] = now + min(ttl, 3600)
        return tok
    except Exception:
        return None


def read_sellsy_context(sender_email: str, sender_domain: str, company_hint: str = '', ao_path: Path = SELLSY_AO_FALLBACK_PATH) -> dict[str, Any]:
    dom = (sender_domain or '').strip().lower()
    email = (sender_email or '').strip().lower()
    if not dom and not email:
        return {'available': False, 'matches': []}
    query = company_hint.strip() or (dom.split('.')[0] if dom and dom not in {'gmail.com', 'outlook.com', 'hotmail.com', 'yahoo.com', 'orange.fr', 'wanadoo.fr', 'free.fr'} else email)
    token = _get_sellsy_token()
    matches: list[str] = []
    if token and query and len(query) >= 3:
        try:
            r = requests.get(
                'https://api.sellsy.com/v2/search',
                params={'q': query},
                headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'},
                timeout=6,
            )
            if r.ok:
                data = r.json() if r.content else {}
                rows = data.get('data') if isinstance(data, dict) else []
                for row in (rows or [])[:6]:
                    if isinstance(row, dict):
                        rtype = str(row.get('_type') or row.get('type') or 'entity')
                        name = str(row.get('name') or row.get('subject') or row.get('full_name') or row.get('title') or '').strip()
                        if name:
                            matches.append(f'{rtype}: {name[:80]}')
                if matches:
                    return {'available': True, 'source': 'sellsy_v2_api', 'matches': matches[:6]}
        except Exception:
            pass
    if ao_path.exists() and query and len(query) >= 3:
        try:
            raw = ao_path.read_text(encoding='utf-8', errors='replace')
            qlow = query.lower()
            if qlow in raw.lower():
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else (parsed.get('opportunities') or parsed.get('data') or [])
                for it in items:
                    if isinstance(it, dict) and qlow in json.dumps(it, ensure_ascii=False).lower():
                        label = str(it.get('name') or it.get('subject') or it.get('title') or 'AO')[:80]
                        matches.append(f'ao_cache: {label}')
                        if len(matches) >= 4:
                            break
                if matches:
                    return {'available': True, 'source': 'sellsy_ao_cache', 'matches': matches}
        except Exception:
            pass
    return {'available': bool(token), 'source': 'sellsy_v2_api' if token else 'none', 'matches': []}


def detect_register_from_sent(
    sent_samples: list[dict[str, Any]],
    thread_messages: list[dict[str, Any]],
    lang: str,
    category: str,
    contact_override: str | None = None,
) -> dict[str, str]:
    if contact_override in {'tu', 'vous', 'du', 'Sie', 'informal', 'formal'}:
        return {'register': contact_override, 'source': 'contact_memory_override'}
    is_prospect_or_vip = category in {'vip_sensitive', 'prospect_reply', 'commercial_prospect', 'legal_finance'}
    sent_text = '\n'.join(str(s.get('bodyExcerpt') or '') for s in sent_samples if s.get('exactMatch') or len(sent_samples) <= 3)
    if lang == 'fr':
        if sent_text:
            tu_hits = len(TU_FR_RE.findall(sent_text))
            vous_hits = len(VOUS_FR_RE.findall(sent_text))
            if tu_hits >= 2 and tu_hits > vous_hits:
                return {'register': 'tu', 'source': 'sent_history'}
            if vous_hits >= 1 and vous_hits >= tu_hits:
                return {'register': 'vous', 'source': 'sent_history'}
        if not is_prospect_or_vip and thread_messages:
            incoming_text = '\n'.join(m.get('excerpt', '') for m in thread_messages if not m.get('isOwn'))
            if len(TU_FR_RE.findall(incoming_text)) >= 2 and len(VOUS_FR_RE.findall(incoming_text)) == 0:
                return {'register': 'tu', 'source': 'incoming_thread'}
        return {'register': 'vous', 'source': 'default_rule49_formal'}
    if lang == 'de':
        if sent_text:
            if len(DU_DE_RE.findall(sent_text)) >= 2 and len(SIE_DE_RE.findall(sent_text)) == 0:
                return {'register': 'du', 'source': 'sent_history'}
            if len(SIE_DE_RE.findall(sent_text)) >= 1:
                return {'register': 'Sie', 'source': 'sent_history'}
        return {'register': 'Sie', 'source': 'default_formal'}
    return {'register': 'formal' if is_prospect_or_vip else 'neutral_pro', 'source': 'default'}


def _headers_of(msg: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in (msg.get('payload') or {}).get('headers') or []:
        k = str(item.get('name') or '').lower()
        if k:
            out[k] = str(item.get('value') or '')
    return out


def build_evidence_pack(
    *,
    access: str,
    msg: dict[str, Any],
    headers: dict[str, str],
    body_text: str,
    item: dict[str, Any],
    runtime_sources: dict[str, list[str]],
    work_api_key: str | None,
    work_base_url: str,
    contact_register_override: str | None = None,
    own_senders: frozenset[str] = frozenset({'thibault@robinswood.io', 'robb@robinswood.io', 'thibault@youcom.io', 'hello@youcom.io'}),
    thread_cache: dict[str, list[dict[str, Any]]] | None = None,
    sent_cache: dict[str, list[dict[str, Any]]] | None = None,
    sellsy_cache: dict[str, dict[str, Any]] | None = None,
    memory_cache: dict[str, dict[str, Any]] | None = None,
    work_cache: dict[str, dict[str, Any]] | None = None,
    busy_cache: dict[str, list[dict[str, str]]] | None = None,
    policy: dict[str, Any] | None = None,
    read_attachments: bool = True,
) -> dict[str, Any]:
    tid = str(item.get('threadId') or '')
    mid = str(item.get('messageId') or '')
    sender_email = str(item.get('from') or '').strip().lower()
    domain = str(item.get('domain') or '').strip().lower()
    project_slug = item.get('projectSlug')
    lang = str(item.get('language') or 'fr')
    category = str(item.get('category') or 'general')
    subject = str(item.get('subject') or '')

    thread_messages: list[dict[str, Any]] = []
    if tid:
        if thread_cache is not None and tid in thread_cache:
            thread_messages = thread_cache[tid]
        else:
            try:
                t_raw = get_thread(access, tid, fmt='full')
                for tmsg in (t_raw.get('messages') or [])[-8:]:
                    th = _headers_of(tmsg)
                    tfrom = th.get('from', '')
                    t_is_own = any(o in tfrom.lower() for o in own_senders)
                    tbody = extract_plain_body(tmsg.get('payload') or {})
                    excerpt = tbody[:700].strip() if tbody else str(tmsg.get('snippet') or '')[:400]
                    thread_messages.append({
                        'id': str(tmsg.get('id') or ''),
                        'date': th.get('date', ''),
                        'from': tfrom[:100],
                        'isOwn': t_is_own,
                        'labelIds': list(tmsg.get('labelIds') or []),
                        'subject': th.get('subject', '')[:120],
                        'excerpt': excerpt,
                    })
                if thread_cache is not None:
                    thread_cache[tid] = thread_messages
            except Exception:
                thread_messages = []

    if sent_cache is not None and sender_email in sent_cache:
        sent_samples = sent_cache[sender_email]
    else:
        sent_samples = list_sent_messages_to(access, sender_email, domain=domain, max_results=5) if sender_email else []
        if sent_cache is not None and sender_email:
            sent_cache[sender_email] = sent_samples

    if project_slug:
        if memory_cache is not None and project_slug in memory_cache:
            proj_mem = memory_cache[project_slug]
        else:
            proj_mem = read_project_memory(project_slug)
            if memory_cache is not None:
                memory_cache[project_slug] = proj_mem
    else:
        proj_mem = {'available': False, 'slug': None, 'excerpt': '', 'devProdHints': []}

    if project_slug:
        if work_cache is not None and project_slug in work_cache:
            work_state = work_cache[project_slug]
        else:
            work_state = read_work_project_state(project_slug, work_api_key, work_base_url)
            if work_cache is not None:
                work_cache[project_slug] = work_state
    else:
        work_state = {'available': False, 'reason': 'no_project_slug'}

    skey = f'{sender_email}|{domain}'
    if sellsy_cache is not None and skey in sellsy_cache:
        sellsy_ctx = sellsy_cache[skey]
    else:
        sellsy_ctx = read_sellsy_context(sender_email, domain, company_hint=str(item.get('projectLabel') or ''))
        if sellsy_cache is not None:
            sellsy_cache[skey] = sellsy_ctx

    attachments_read: list[dict[str, Any]] = []
    if read_attachments:
        metas = extract_attachments_meta(msg.get('payload') or {})
        for meta in metas[:4]:
            fname = str(meta.get('filename') or '')
            mime = str(meta.get('mimeType') or '')
            if not (fname.lower().endswith(('.pdf', '.xlsx', '.csv', '.txt')) or 'pdf' in mime or 'spreadsheet' in mime or mime.startswith('text/')):
                continue
            raw_b = b''
            try:
                if meta.get('attachmentId') and legacy_gmail_read_enabled():
                    raw_b = fetch_attachment_bytes(access, mid, str(meta['attachmentId']))
                elif meta.get('inlineData'):
                    d = str(meta['inlineData'])
                    raw_b = base64.urlsafe_b64decode(d + '=' * (-len(d) % 4))
            except Exception:
                raw_b = b''
            extracted = extract_attachment_text(fname, mime, raw_b)
            if extracted:
                attachments_read.append({'filename': fname, 'chars': len(extracted), 'excerpt': extracted[:1800]})

    reg_info = detect_register_from_sent(sent_samples, thread_messages, lang, category, contact_override=contact_register_override)
    is_fwd = is_forwarded_email(subject, body_text)
    rt_signals = runtime_sources.get(project_slug or '', [])
    last_is_own = thread_last_message_is_own(thread_messages)

    cal_info: dict[str, Any] | None = None
    cal_labels: list[str] = []
    if not last_is_own and is_scheduling_request(subject, body_text):
        cal_info = fetch_available_meeting_slots(
            access, policy, lang=lang, in_person=is_in_person_requested(subject, body_text), busy_cache=busy_cache,
        )
        cal_labels = [str(s['label']) for s in (cal_info.get('slots') or []) if isinstance(s, dict) and s.get('label')]

    evidence_sources: list[str] = []
    if len(thread_messages) > 0:
        evidence_sources.append(f'gmail_thread:{len(thread_messages)}')
    if sent_samples:
        evidence_sources.append(f'gmail_sent:{len(sent_samples)}')
    if proj_mem.get('available'):
        evidence_sources.append(f"shared_memory:{proj_mem.get('file')}")
    if work_state.get('available'):
        evidence_sources.append(f'work:{project_slug}')
    if sellsy_ctx.get('matches'):
        evidence_sources.append(f"sellsy:{len(sellsy_ctx['matches'])}")
    if attachments_read:
        evidence_sources.append(f'attachments:{len(attachments_read)}')
    if cal_labels:
        evidence_sources.append(f'calendar_freebusy:{len(cal_labels)}')
    if rt_signals:
        evidence_sources.append(f'runtime:{len(rt_signals)}')

    return {
        'threadMessages': thread_messages,
        'threadMessageCount': max(1, len(thread_messages)),
        'lastMessageIsOwn': last_is_own,
        'calendarSlots': cal_labels,
        'calendarFormat': (cal_info or {}).get('format'),
        'sentFewShot': sent_samples[:5],
        'detectedRegister': reg_info['register'],
        'registerSource': reg_info['source'],
        'projectMemory': proj_mem,
        'workState': work_state,
        'sellsyContext': sellsy_ctx,
        'attachmentsRead': attachments_read,
        'runtimeSignals': rt_signals,
        'evidenceSources': evidence_sources,
        'isForward': is_fwd,
        'forwarderEmail': sender_email if is_fwd else None,
    }
