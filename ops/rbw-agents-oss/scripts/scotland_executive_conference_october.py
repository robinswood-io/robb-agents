#!/usr/bin/env python3
"""Bounded Scottish executive conference campaign. No advertising or CRM mutation."""
from __future__ import annotations
import argparse, base64, copy, fcntl, hashlib, html, json, os, random, re, time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path
from urllib import request, parse, error
from zoneinfo import ZoneInfo

from lib.rbw_campaign_pg_adapter import (
    CampaignStateStore,
    default_sovereign_client,
    find_gmail_artifact_by_id,
    open_campaign_store,
    search_gmail_artifacts,
)
from lib.rbw_pg_state_store import (
    allow_legacy_gmail_read,
    legacy_sqlite_read_import_enabled,
    load_legacy_sqlite_rows_readonly,
)

WS = Path('/home/craft/.craft-agent/workspaces/my-workspace-2')
ROOT = WS / 'campaigns/ops/product-campaigns/scotland-executive-conference-october-2026'
GLOBAL_SUPPRESSION = WS / 'campaigns/contact-suppression.json'
OPS_REPORT = WS / 'campaigns/ops/scotland-executive-conference-october-last.json'
SENDER = 'thibault@robinswood.io'
GMAIL = 'https://gmail.googleapis.com/gmail/v1/users/me'
DAILY40_PROFILE = '2026-10-02.40-split'
DAILY40_WINDOWS = [['09:00', '12:00'], ['14:00', '18:00']]
DAILY40_CRON = '*/10 9-11,14-17 * * 1-5'

GENERIC = re.compile(r'^(info|hello|contact|sales|support|admin|press|jobs|office|team|noreply)@', re.I)

def now():
    return datetime.now(timezone.utc)

def stamp(t):
    return t.isoformat().replace('+00:00', 'Z')

def dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()

def read(path):
    return json.loads(Path(path).read_text())

def save(path, value):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name('.' + p.name + '.' + str(os.getpid()))
    with tmp.open('w') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)

def signed_scope(contract):
    return {k: contract[k] for k in ['campaignId', 'event', 'limits', 'templates', 'items', 'sender', 'language', 'paidAdsAllowed', 'crmMutationAllowed']}

def require(condition, message='contract_guard_failed'):
    if not condition:
        raise AssertionError(message)

def verify_contract(c):
    require(c['campaignId'] == 'scotland-executive-conference-october-2026')
    require(c['authorization']['scopeSha256'] == digest(signed_scope(c)), 'authorization_scope_changed')
    require(c['authorization']['source'] == 'human_campaign_launch_request_2026-09-30')
    require(c['sender'] == SENDER and c['language'] == 'en-GB')
    require(c['event']['start'] == '2026-10-07' and c['event']['end'] == '2026-10-14')
    profile = c['limits'].get('cadenceProfile')
    require(profile in (None, DAILY40_PROFILE), 'unapproved_cadence_profile')
    if profile == DAILY40_PROFILE:
        limits = c['limits']
        expected = {'dailyTouches':40, 'weeklyTouches':200, 'hourlyTouches':6,
                    'minimumSendIntervalSeconds':600, 'maxRunTouches':1}
        require(all(type(limits.get(k)) is int and limits[k] == v for k,v in expected.items()), 'unapproved_daily40_caps')
        require(limits.get('timezone') == 'Europe/London' and limits.get('sendingWindows') == DAILY40_WINDOWS, 'unapproved_daily40_windows')
        change = c['authorization'].get('dailyScheduleChange', {})
        require(change.get('source') == 'human_campaign_daily40_split_window_request_2026-10-02', 'daily40_authorization_missing')
        prior = change.get('previousLimits', {})
        require(all(prior.get(k) == v for k,v in {'dailyTouches':10, 'weeklyTouches':100,
                    'hourlyTouches':3, 'minimumSendIntervalSeconds':1200, 'maxRunTouches':1}.items())
                    and 'cadenceProfile' not in prior and 'sendingWindows' not in prior, 'unapproved_previous_cadence')
        previous_scope = signed_scope(c) | {'limits':prior}
        require(digest(previous_scope) == change.get('previousScopeSha256'), 'daily40_prior_scope_mismatch')
    else:
        require('sendingWindows' not in c['limits'], 'unapproved_sending_windows')
        require(0 < c['limits']['dailyTouches'] <= 10 and 0 < c['limits']['weeklyTouches'] <= 100)
    require(0 < c['limits']['maxCompanies'] <= 500 and len(c['items']) <= c['limits'].get('maxContacts', c['limits']['maxCompanies']) <= 500)
    require(len({x['email'] for x in c['items']}) == len(c['items']), 'duplicate_recipient')
    require(len({x['id'] for x in c['items']}) == len(c['items']), 'duplicate_item_id')
    require(len({x['domain'] for x in c['items']}) <= c['limits']['maxCompanies'])
    require(0 < c['limits'].get('maxRunTouches', 10) <= 10)
    pacing_keys = ['hourlyTouches', 'minimumSendIntervalSeconds']
    if profile is None and any(k in c['limits'] for k in pacing_keys):
        require(all(k in c['limits'] for k in pacing_keys), 'incomplete_pacing_limits')
        require(type(c['limits']['hourlyTouches']) is int and 0 < c['limits']['hourlyTouches'] <= 3, 'unsafe_hourly_touch_limit')
        require(type(c['limits']['minimumSendIntervalSeconds']) is int and c['limits']['minimumSendIntervalSeconds'] >= 1200, 'unsafe_minimum_send_interval')
    require(c['limits']['firstOutboundDate'] == '2026-10-01')
    require(c['limits']['lastInitialDate'] <= '2026-10-08' and c['limits']['lastOutboundDate'] <= '2026-10-13')
    require(c['limits']['maxFollowups'] == 1)
    require(c['paidAdsAllowed'] is False and c['crmMutationAllowed'] is False)
    if 'programme' in c['templates']:
        require(c['templates']['programme'].get('url') == 'https://orion.rbw.ovh/campaigns/scotland-october-2026/index.html', 'unapproved_programme_destination')
        require(c['templates']['programme']['url'] in c['templates']['programme']['body'], 'programme_link_missing')
    require(c['activation'] in ['prepared', 'active', 'paused', 'complete'])

def pacing(db: CampaignStateStore, limits, t):
    # Every durable reservation consumes capacity, including unresolved sends.
    stamps = []
    for row in db.list_items('touch'):
        checks_raw = row.get('checks')
        checks_obj = json.loads(checks_raw) if isinstance(checks_raw, str) and checks_raw else (checks_raw if isinstance(checks_raw, dict) else {})
        verified_at = checks_obj.get('gmailSentAt', row['created'])
        stamps.append(max(dt(str(row['created'])), dt(str(verified_at))))
    hourly = sum(x > t - timedelta(hours=1) for x in stamps)
    remaining = max(0, (max(stamps) + timedelta(seconds=limits.get('minimumSendIntervalSeconds', 0)) - t).total_seconds()) if stamps else 0
    reasons = []
    if 'hourlyTouches' in limits and hourly >= limits['hourlyTouches']:
        reasons.append('rolling_hourly_touch_cap_reached')
    if 'minimumSendIntervalSeconds' in limits and remaining > 0:
        reasons.append('minimum_send_interval_not_elapsed')
    return {'hourlyTouchesUsed':hourly, 'waitSeconds':remaining, 'blockingReasons':reasons}

def fresh(value, t, days):
    try:
        age = t - dt(value)
        return timedelta(0) <= age <= timedelta(days=days)
    except (ValueError, TypeError, AttributeError):
        return False

def eligible(item, proof, t):
    reasons = []
    if not re.fullmatch(r'CEO|Chief Executive Officer|Managing Director|Chief (?:Operating|Financial|Technology|Information|Marketing|Revenue|Commercial|People|Human Resources|Digital|Strategy) Officer', item.get('role', ''), re.I):
        reasons.append('not_verified_executive')
    if item.get('employeeMinimum', 0) <= 35 or not item.get('employeeEvidenceUrl'):
        reasons.append('strict_headcount_not_proven')
    if not item.get('scottishHeadquarters') or item.get('corporateType') != 'limited_company':
        reasons.append('scottish_corporate_scope_not_proven')
    for key in ['roleEvidenceUrl', 'legalEvidenceUrl', 'locationEvidenceUrl']:
        if not str(item.get(key, '')).startswith('https://'):
            reasons.append('missing_' + key)
    if not fresh(item.get('roleCheckedAt'), t, 14):
        reasons.append('role_evidence_stale')
    email = item.get('email', '')
    if not re.fullmatch(r'[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+', email) or GENERIC.search(email) or email.split('@')[-1] != item.get('domain'):
        reasons.append('invalid_personal_professional_address')
    if not proof or not fresh(proof.get('checkedAt'), t, 30) or proof.get('result') not in ['deliverable', 'valid'] or proof.get('acceptAll') is not False or proof.get('score', 0) < 90:
        reasons.append('deliverability_stale_or_unproven')
    return reasons

def window(t, limits=None):
    local = t.astimezone(ZoneInfo('Europe/London'))
    if limits and limits.get('cadenceProfile') == DAILY40_PROFILE:
        minute = local.hour * 60 + local.minute
        return local.weekday() < 5 and (540 <= minute < 720 or 840 <= minute < 1080)
    return local.weekday() < 5 and 9 <= local.hour < 17

def daily40_contract(original):
    """Change pacing only; bind unchanged recipients/copy to the previous scope."""
    verify_contract(original)
    if original['limits'].get('cadenceProfile') == DAILY40_PROFILE:
        return copy.deepcopy(original)
    require(all(original['limits'].get(k) == v for k,v in {
        'dailyTouches':10, 'weeklyTouches':100, 'hourlyTouches':3,
        'minimumSendIntervalSeconds':1200, 'maxRunTouches':1}.items()), 'unexpected_existing_campaign_caps')
    updated = copy.deepcopy(original)
    updated['limits'].update(dailyTouches=40, weeklyTouches=200, hourlyTouches=6,
        minimumSendIntervalSeconds=600, maxRunTouches=1, cadenceProfile=DAILY40_PROFILE,
        timezone='Europe/London', sendingWindows=copy.deepcopy(DAILY40_WINDOWS),
        hours='09:00-12:00 and 14:00-18:00 Monday-Friday')
    updated['authorization']['dailyScheduleChange'] = {
        'source':'human_campaign_daily40_split_window_request_2026-10-02',
        'authorizedAt':stamp(now()), 'previousScopeSha256':original['authorization']['scopeSha256'],
        'previousLimits':copy.deepcopy(original['limits']),
        'humanInstruction':"il faut augmenter à 40 l'envoi journalier de 9h à 12h et de 14h à 18h",
        'audienceAndCopyUnchanged':True, 'weeklyTouches':200}
    updated['authorization']['scopeSha256'] = digest(signed_scope(updated))
    verify_contract(updated)
    return updated

def role_focus(item):
    role = item.get('role', '').lower()
    if 'financial' in role: return 'the cost of a workflow, its business value and the evidence needed to control it'
    if 'operating' in role: return 'handoffs, delivery delays and the checks needed before automating a process'
    if 'technology' in role or 'information' in role or 'digital' in role: return 'a bounded workflow, model choice and evidence that the integration works'
    return 'leadership capacity, margin and choosing one workflow worth improving'

def body(c, item, variant, step, original=None):
    template = c['templates'][step if step in ['followup','programme'] else variant]
    return {
        'subject': ('Re: ' + (original['subject'] if original else c['templates'][variant]['subject']) if step in ['followup','programme'] else template['subject']).format(company=item['company']),
        'body': template['body'].format(firstName=item['firstName'], company=item['company'], relevance=item['relevance'], roleFocus=role_focus(item)),
        'copyVersion': template.get('version','legacy')
    }

def business_days(a, b):
    day, count = a.astimezone(ZoneInfo('Europe/London')).date(), 0
    end = b.astimezone(ZoneInfo('Europe/London')).date()
    while day < end:
        day += timedelta(days=1)
        count += day.weekday() < 5
    return count

def plain(payload):
    if payload.get('mimeType') == 'text/plain':
        data = payload.get('body', {}).get('data', '')
        return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', 'replace')
    for part in payload.get('parts', []):
        found = plain(part)
        if found:
            return found
    if payload.get('mimeType') == 'text/html':
        data = payload.get('body', {}).get('data', '')
        text = base64.urlsafe_b64decode(data + '=' * (-len(data) % 4)).decode('utf-8', 'replace')
        return html.unescape(re.sub('<[^>]+>', ' ', text))
    return ''

def header(m, key):
    return next((h['value'] for h in m.get('payload', {}).get('headers', []) if h['name'].lower() == key.lower()), '').strip()

def addresses(value):
    return sorted(a.lower() for _, a in getaddresses([value]) if a)

def attachments(p):
    return bool(p.get('filename')) or any(attachments(x) for x in p.get('parts', []))

def classify(m):
    # Work on the new response only. Never learn from the quoted invitation.
    text = re.split(r'(?im)^On .{0,200}wrote:|^From:|^_{4,}|^-{4,}.*Original Message|^>', plain(m.get('payload', {})))[0].strip().lower()
    auto = header(m, 'Auto-Submitted').lower()
    if ('auto-replied' in auto or re.search(r'out of (?:the )?office|automatic reply|on annual leave', text)):
        return 'automatic_reply', text[:600]
    if re.search(r'spam|complaint|report(?:ed|ing) you', text):
        return 'complaint', text[:600]
    if re.search(r'unsubscribe|remove me|do not contact|stop emailing|no thanks|not interested|not relevant', text):
        return 'opt_out_or_negative', text[:600]
    if re.search(r'undeliverable|delivery.*fail|5\.1\.1|address.*not found', text):
        return 'delivery_failure', text[:600]
    if re.search(r'\bnot\b|\bno\b|\bdon.t\b|\bwon.t\b', text):
        return 'reply_received', text[:600]
    if re.search(r"\b(?:send|share|see|receive|get|forward)\b.{0,60}\b(?:programme|program|agenda|one.page)\b|\b(?:programme|program|agenda)\b.{0,40}\bplease\b", text):
        return 'programme_requested', text[:600]
    if re.search(r"\b(?:we|our|i)\b", text) and re.search(r"\b(?:[0-9]+(?:\.[0-9]+)?|five|ten|fifteen|twenty|forty)\s*(?:hours?|days?|minutes?)\b", text) and re.search(r"\b(?:invoices?|reconcil\w*|quot\w*|reports?|orders?|approvals?|handoffs?|data entry|follow.?up)\b", text):
        return 'qualified_need', text[:600]
    if re.search(r"\b(?:yes\b|interested|sounds (?:useful|good|interesting)|please (?:send|share)|let.s (?:talk|discuss|arrange)|happy to (?:discuss|talk))", text):
        return 'qualified_interest', text[:600]
    return 'reply_received', text[:600]

class Gateway:
    def __init__(self):
        creds = read('/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json')['installed']
        tokens = read('/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json')
        data = parse.urlencode(dict(client_id=creds['client_id'], client_secret=creds['client_secret'], refresh_token=tokens['refresh_token'], grant_type='refresh_token')).encode()
        with request.urlopen(request.Request(creds['token_uri'], data=data), timeout=25) as r:
            self.token = json.load(r)['access_token']
        require(self.call('/profile')['emailAddress'].lower() == SENDER, 'unexpected_gmail_account')
        self.identity = None

    def call(self, path, data=None):
        headers = {'Authorization': 'Bearer ' + self.token}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        # Only idempotent reads may retry. A Gmail write with an ambiguous
        # outcome remains reserved in PG19 and is reconciled on the next run.
        attempts = 3 if data is None else 1
        for attempt in range(attempts):
            try:
                with request.urlopen(request.Request(GMAIL + path, data=json.dumps(data).encode() if data is not None else None, headers=headers), timeout=25) as r:
                    return json.load(r)
            except error.HTTPError as exc:
                if exc.code not in (500, 502, 503, 504) or attempt + 1 >= attempts:
                    raise
                retry_after = exc.headers.get('Retry-After', '') if exc.headers else ''
                # A long or dated server cooldown is left to the next native tick.
                if retry_after and (not retry_after.isdecimal() or int(retry_after) > 30):
                    raise
                delay = max(2 ** (attempt + 1), int(retry_after or 0))
                exc.close()
                time.sleep(delay)

    def search(self, query):
        return self.call('/messages?' + parse.urlencode({'q': query, 'maxResults': 100})).get('messages', [])

    def get(self, message_id):
        return self.call('/messages/' + message_id + '?format=full')

    def prepare(self, item, draft, operation, parent=None):
        if self.identity is None:
            self.identity = next(x for x in self.call('/settings/sendAs')['sendAs'] if x['sendAsEmail'].lower() == SENDER)
        identity = self.identity
        signature = identity.get('signature', '').strip()
        require(signature and identity.get('verificationStatus') in [None, 'accepted'], 'sender_signature_not_ready')
        sig_text = html.unescape(re.sub('<[^>]+>', ' ', re.sub(r'<br\s*/?>', '\n', signature)))
        expected = draft['body'].strip() + '\n\n' + sig_text.strip() + '\n'
        m = EmailMessage()
        m['From'], m['To'], m['Subject'] = SENDER, item['email'], draft['subject']
        m['Message-ID'] = '<' + operation + '@robinswood.io>'
        m['X-RBW-Campaign'] = 'scotland-executive-conference-october-2026'
        m['X-RBW-Operation'] = operation
        if parent:
            m['In-Reply-To'] = header(parent, 'Message-ID')
            m['References'] = header(parent, 'Message-ID')
        m.set_content(expected)
        m.add_alternative('<div>' + html.escape(draft['body']).replace('\n', '<br>') + '</div><br>' + signature, subtype='html')
        raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
        return raw, expected, hashlib.sha256(signature.encode()).hexdigest()

    def send(self, raw, thread_id=None):
        data = {'raw': raw}
        if thread_id:
            data['threadId'] = thread_id
        from outbound_sender_guard import shared_send
        return shared_send(self, raw, thread_id, lambda: self.call('/messages/send', data))

def verify_effect(gateway, sent_id, item, draft, operation, expected, thread_id=None):
    m = gateway.get(sent_id)
    checks = {
        'sent': 'SENT' in m.get('labelIds', []),
        'to': addresses(header(m, 'To')) == [item['email']],
        'from': addresses(header(m, 'From')) == [SENDER],
        'noCcOrBcc': not header(m, 'Cc') and not header(m, 'Bcc'),
        'subject': header(m, 'Subject') == draft['subject'],
        'bodyAndSignature': plain(m['payload']).replace('\r\n', '\n') == expected,
        'operation': header(m, 'X-RBW-Operation') == operation,
        'noAttachment': not attachments(m['payload']),
        'thread': not thread_id or m['threadId'] == thread_id,
    }
    return all(checks.values()), m, checks

def database(root, *, store=None):
    del root
    return open_campaign_store(campaign='scotland-executive-conference-october-2026', namespace='scotland', store=store)

def import_legacy_sqlite_readonly(db: CampaignStateStore, sqlite_path: Path) -> dict[str, int]:
    """Import lecture seule depuis SQLite legacy si RBW_LEGACY_SQLITE_READ_IMPORT=1."""
    if not legacy_sqlite_read_import_enabled():
        return {'touches': 0, 'replies': 0}
    touches = load_legacy_sqlite_rows_readonly(sqlite_path, 'SELECT * FROM touches')
    replies = load_legacy_sqlite_rows_readonly(sqlite_path, 'SELECT * FROM replies')
    for row in touches:
        key = f"{row['item']}:{row['step']}"
        db.put_item('touch', key, row, state=str(row.get('state') or 'pending'))
    for row in replies:
        db.put_item('reply', str(row['gmail_id']), {**row, 'kind_value': row.get('kind')}, state=str(row.get('kind') or 'reply_received'))
    return {'touches': len(touches), 'replies': len(replies)}

def suppressed(path):
    obj = read(path)
    out = set()
    for row in obj.get('blockedRecipients', []) + obj.get('records', []):
        if row.get('active') is True or row.get('status') in ['do_not_contact','blocked','unsubscribe','opt_out','bounced_invalid_email'] or str(row.get('status','')).startswith('cooldown_'):
            out.add((row.get('email') or row.get('value') or '').lower())
    return out

def add_suppression(email, reason, message_id):
    with GLOBAL_SUPPRESSION.with_suffix('.lock').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        obj = read(GLOBAL_SUPPRESSION)
        if email not in suppressed(GLOBAL_SUPPRESSION):
            obj.setdefault('records', []).append({'email':email,'active':True,'status':'do_not_contact','reason':reason,'sourceGmailMessageId':message_id,'campaignId':'scotland-executive-conference-october-2026','createdAt':stamp(now())})
            obj['updatedAt'] = stamp(now())
            save(GLOBAL_SUPPRESSION, obj)

def learn(db: CampaignStateStore, t, copy_version=None):
    result = {}
    touches = db.list_items('touch')
    replies = db.list_items('reply')
    for v in ['A','B']:
        matured = [x['item'] for x in touches if x.get('step')=='initial' and x.get('state')=='sent_verified' and x.get('variant')==v and business_days(dt(str(x['created'])),t) >= 3 and (copy_version is None or json.loads(str(x['draft'])).get('copyVersion','legacy') == copy_version)]
        reward_kind = 'qualified_need' if copy_version else 'qualified_interest'
        success = len({x['item'] for x in replies if (x.get('kind_value') or x.get('kind'))==reward_kind} & set(matured))
        result[v] = {'maturedCompanies':len(matured),'qualifiedCompanies':success,'posteriorMean':(1+success)/(2+len(matured))}
    # Balanced exploration until evidence is adequate; technical success is not a reward.
    ready = all(x['maturedCompanies'] >= 8 for x in result.values()) and sum(x['qualifiedCompanies'] for x in result.values()) >= 3
    rng = random.Random(20261007)
    probability_a = sum(rng.betavariate(1+result['A']['qualifiedCompanies'],1+result['A']['maturedCompanies']-result['A']['qualifiedCompanies']) > rng.betavariate(1+result['B']['qualifiedCompanies'],1+result['B']['maturedCompanies']-result['B']['qualifiedCompanies']) for _ in range(5000))/5000 if ready else .5
    winner = ('A' if probability_a >= .95 else 'B' if probability_a <= .05 else None) if ready else None
    return {'arms':result,'winner':winner,'allocation':'balanced' if not winner else '75_percent_winner_25_percent_exploration','reward':'one_qualified_need_per_company' if copy_version else 'one_qualified_interest_per_company','copyVersion':copy_version or 'legacy','probabilityABeatsB':probability_a,'minMaturedCompaniesPerArm':8,'opensUsed':False,'automaticBudgetOrAudienceChanges':False}

def _read_gmail_search(g, sovereign_client, query: str) -> list[dict[str, object]]:
    if sovereign_client is not None:
        return search_gmail_artifacts(sovereign_client, query, limit=50)
    return [{'id': m['id']} for m in g.search(query)]

def _read_gmail_get(g, sovereign_client, message_id: str) -> dict[str, object] | None:
    if sovereign_client is not None:
        return find_gmail_artifact_by_id(sovereign_client, message_id)
    return g.get(message_id)

def run(root=ROOT, gateway=None, apply=False, t=None, suppression_path=GLOBAL_SUPPRESSION, *, store=None, sovereign_client=None):
    realtime = t is None
    t = t or now()
    c = read(root / 'campaign-contract.json')
    verify_contract(c)
    proofs = read(root / 'email-evidence.json').get('items', {})
    # Public evidence may be refreshed without changing the authorized recipients or copy.
    evidence_path=root/'audience-preparation.json'
    current_evidence={x['id']:x for x in read(evidence_path).get('items',[])} if evidence_path.exists() else {}
    evidence_keys=['role','roleEvidenceUrl','roleCheckedAt','legalEvidenceUrl','corporateType','qualification']
    for item in c['items']:
        evidence=current_evidence.get(item['id'],{})
        if evidence.get('qualification')=='qualified_public_role_and_provider_company_evidence' and all(evidence.get(k)==item.get(k) for k in ['email','domain','contactName']):
            url=parse.urlparse(evidence.get('roleEvidenceUrl',''))
            if url.scheme=='https' and url.hostname in [item['domain'],'www.'+item['domain']]:
                item.update({k:evidence[k] for k in evidence_keys if k in evidence})
    db = database(root, store=store)
    decision = []
    # Pending sends are reconciled, never automatically repeated after an unknown outcome.
    g = gateway
    sov = None if allow_legacy_gmail_read() else default_sovereign_client(sovereign_client)
    if apply:
        g = g or Gateway()
        for row in [x for x in db.list_items('touch') if x.get('state') != 'sent_verified']:
            matches = _read_gmail_search(g, sov, 'in:sent rfc822msgid:' + str(row['operation']) + '@robinswood.io')
            if len(matches) == 1:
                item = next(x for x in c['items'] if x['id'] == row['item'])
                ok,m,checks = verify_effect(g,str(matches[0]['id']),item,json.loads(str(row['draft'])),str(row['operation']),str(row['expected']),row.get('thread_id'))
                if ok:
                    checks['gmailSentAt'] = stamp(datetime.fromtimestamp(int(m['internalDate'])/1000,timezone.utc))
                    updated_row = {**row, 'state': 'sent_verified', 'gmail_id': m['id'], 'thread_id': m['threadId'], 'checks': json.dumps(checks)}
                    db.put_item('touch', f"{row['item']}:{row['step']}", updated_row, state='sent_verified', recipient_email=item['email'])
        verified_initials=[x for x in db.list_items('touch') if x.get('step')=='initial' and x.get('state')=='sent_verified']
        for row in verified_initials:
            item = next(x for x in c['items'] if x['id']==row['item'])
            if sov is not None:
                messages = [m for m in search_gmail_artifacts(sov, item['email'], limit=50) if m.get('threadId') == row.get('thread_id') or (addresses(header(m,'From'))==[item['email']] and SENDER in addresses(header(m,'To')))]
            else:
                messages = g.call('/threads/' + str(row['thread_id']) + '?format=full').get('messages',[])
                for match in g.search('after:'+dt(str(row['created'])).date().isoformat()+' from:'+item['email']+' -in:sent'):
                    if match['id'] not in {m['id'] for m in messages}:
                        m=g.get(match['id'])
                        if addresses(header(m,'From'))==[item['email']] and SENDER in addresses(header(m,'To')):
                            messages.append(m)
            for m in messages:
                if 'SENT' in m.get('labelIds', []) or int(m.get('internalDate',0)) <= dt(str(row['created'])).timestamp()*1000:
                    continue
                kind,evidence = classify(m)
                invitation=json.loads(str(row['draft']))
                if kind=='qualified_interest' and 'one-page programme' in invitation['body'].lower() and re.fullmatch(r"yes[,.! ]*(?:please[.! ]*)?|please[.! ]*|sure[.! ]*", evidence):
                    kind='programme_requested'
                if (addresses(header(m,'From')) != [item['email']] or m.get('threadId') != row.get('thread_id')) and kind in ['qualified_interest','qualified_need','programme_requested']:
                    kind='reply_received'
                db.put_item_if_absent('reply', str(m['id']), {'gmail_id':m['id'],'item':item['id'],'kind':kind,'kind_value':kind,'observed':stamp(t),'evidence':evidence}, state=kind, recipient_email=item['email'])
                if kind in ['opt_out_or_negative','complaint','delivery_failure']:
                    add_suppression(item['email'],kind,str(m['id']))
        if verified_initials:
            since=min(dt(str(r['created'])).date().isoformat() for r in verified_initials)
            bounce_refs = _read_gmail_search(g, sov, 'after:'+since+' -in:sent {from:mailer-daemon from:postmaster subject:undeliverable subject:"delivery status"}')
            for found in bounce_refs:
                m = found if sov is not None else _read_gmail_get(g, sov, str(found['id']))
                if m is None or 'SENT' in m.get('labelIds',[]):
                    continue
                text=plain(m.get('payload',{}))
                for row in verified_initials:
                    item=next(x for x in c['items'] if x['id']==row['item'])
                    if (str(row['operation']) in text or item['email'].lower() in text.lower()) and classify(m)[0]=='delivery_failure':
                        db.put_item_if_absent('reply', str(m['id']), {'gmail_id':m['id'],'item':item['id'],'kind':'delivery_failure','kind_value':'delivery_failure','observed':stamp(t),'evidence':text[:600]}, state='delivery_failure', recipient_email=item['email'])
                        add_suppression(item['email'],'delivery_failure',str(m['id']))
    if realtime:
        t = now()
        wait = pacing(db, c['limits'], t)['waitSeconds']
        if 0 < wait <= 30:
            time.sleep(wait)
            t = now()
    copy_version=c['templates']['A'].get('version')
    learning = learn(db,t,copy_version)
    all_touches = db.list_items('touch')
    all_replies = db.list_items('reply')
    danger = sum(1 for r in all_replies if (r.get('kind_value') or r.get('kind')) in ('complaint','delivery_failure'))
    unknown = sum(1 for x in all_touches if x.get('state') != 'sent_verified')
    local = t.astimezone(ZoneInfo('Europe/London'))
    daily = sum(dt(str(x['created'])).astimezone(ZoneInfo('Europe/London')).date()==local.date() for x in all_touches)
    weekly = sum(dt(str(x['created'])).astimezone(ZoneInfo('Europe/London')).isocalendar()[:2]==local.isocalendar()[:2] for x in all_touches)
    arm_counts = {v:sum(1 for x in all_touches if x.get('step')=='initial' and x.get('variant')==v) for v in ['A','B']}
    sent_this_run = 0
    company_by_item = {x['id']:x['domain'] for x in c['items']}
    requested={str(r['item']) for r in all_replies if (r.get('kind_value') or r.get('kind'))=='programme_requested'}
    delivered={str(r['item']) for r in all_touches if r.get('step')=='programme'}
    ordered_items=sorted(c['items'],key=lambda item:0 if item['id'] in requested-delivered else 1)
    for item in ordered_items:
        all_touches = db.list_items('touch')
        all_replies = db.list_items('reply')
        reasons = eligible(item,proofs.get(item['email']),t)
        if item['email'] in suppressed(suppression_path):
            reasons.append('suppressed')
        existing = db.get_item('touch', f"{item['id']}:initial")
        owned_company = [x for x in all_touches if x.get('step')=='initial' and company_by_item.get(x['item']) == item['domain'] and x['item'] != item['id']]
        if owned_company:
            reasons.append('another_executive_already_contacted_at_company')
        programme_reply=None
        step,variant,parent,thread = 'initial',('A' if arm_counts['A']<=arm_counts['B'] else 'B'),None,None
        if existing:
            step,variant,thread = 'followup',existing['variant'],existing.get('thread_id')
            response_rows=sorted([r for r in all_replies if r.get('item')==item['id']], key=lambda r:(str(r.get('observed','')),str(r.get('gmail_id',''))))
            requests=[r for r in response_rows if (r.get('kind_value') or r.get('kind'))=='programme_requested']
            negative=any((r.get('kind_value') or r.get('kind')) in ['opt_out_or_negative','complaint','delivery_failure'] for r in response_rows)
            already_programme=db.get_item('touch', f"{item['id']}:programme") is not None
            if requests and not negative and 'programme' in c['templates'] and not already_programme:
                step='programme'
                programme_reply=requests[-1]['gmail_id']
            else:
                if db.get_item('touch', f"{item['id']}:followup") is not None:
                    reasons.append('sequence_complete')
                if response_rows:
                    reasons.append('reply_received_stop_sequence')
                if business_days(dt(str(existing['created'])),t)<3:
                    reasons.append('followup_not_due')
            if existing.get('state') != 'sent_verified':
                reasons.append('initial_effect_not_verified')
        if step=='initial' and local.date().isoformat()>c['limits']['lastInitialDate']:
            reasons.append('initial_window_expired')
        if local.date().isoformat()>c['limits']['lastOutboundDate']:
            reasons.append('campaign_outbound_expired')
        if not window(t, c['limits']):
            reasons.append('outside_london_business_window')
        if local.date().isoformat()<c['limits']['firstOutboundDate']:
            reasons.append('campaign_not_started')
        if c['activation']!='active':
            reasons.append('campaign_not_active')
        if not c['authorization'].get('externalSendAuthorized'):
            reasons.append('external_send_not_authorized')
        if danger or unknown:
            reasons.append('campaign_paused_negative_or_unknown_effect')
        if sent_this_run >= c['limits'].get('maxRunTouches',10):
            reasons.append('paced_run_cap_reached')
        reasons.extend(pacing(db,c['limits'],t)['blockingReasons'])
        if daily>=c['limits']['dailyTouches'] or weekly>=c['limits']['weeklyTouches']:
            reasons.append('touch_cap_reached')
        if learning['winner'] and sum(arm_counts.values())%4!=3 and step=='initial':
            variant=learning['winner']
        draft=body(c,item,variant,step,json.loads(str(existing['draft'])) if existing else None)
        row={'id':item['id'],'company':item['company'],'step':step,'variant':variant,'blockingReasons':sorted(set(reasons)),'status':'blocked' if reasons else 'ready'}
        if not reasons and apply:
            matches=_read_gmail_search(g, sov, 'in:anywhere {to:'+item['email']+' from:'+item['email']+' to:'+item['domain']+' from:'+item['domain']+'}')
            permitted={str(x['gmail_id']) for x in all_touches if x.get('item')==item['id'] and x.get('state')=='sent_verified' and x.get('gmail_id')}
            if step=='programme':
                request_message=_read_gmail_get(g, sov, str(programme_reply))
                require(request_message is not None and addresses(header(request_message,'From')) == [item['email']] and request_message.get('threadId') == thread and 'SENT' not in request_message.get('labelIds',[]), 'programme_request_not_bound_to_recipient_thread')
                permitted.update(str(r['gmail_id']) for r in all_replies if r.get('item')==item['id'])
            if any(str(m['id']) not in permitted for m in matches):
                row.update(status='blocked',blockingReasons=['existing_company_or_recipient_relationship'])
            else:
                if existing:
                    parent=_read_gmail_get(g, sov, str(programme_reply or existing['gmail_id']))
                operation='rbw-scotland-'+digest({'id':item['id'],'step':step,'draft':draft})[:40]
                raw,expected,signature=g.prepare(item,draft,operation,parent)
                require(draft['body'].startswith('Hello '+item['firstName']+',') and 'no thanks' in draft['body'].lower())
                touch_data={'item':item['id'],'step':step,'variant':variant,'created':stamp(t),'state':'pending','operation':operation,'expected':expected,'draft':json.dumps(draft),'signature':signature,'gmail_id':None,'thread_id':thread,'checks':None}
                db.put_item('touch', f"{item['id']}:{step}", touch_data, state='pending', recipient_email=item['email'])
                if step=='initial':arm_counts[variant]+=1
                try:
                    sent=g.send(raw,thread)
                    touch_data.update(gmail_id=sent['id'],thread_id=sent['threadId'])
                    db.put_item('touch', f"{item['id']}:{step}", touch_data, state='pending', recipient_email=item['email'])
                    ok,m,checks=verify_effect(g,sent['id'],item,draft,operation,expected,thread)
                    if ok:
                        checks['gmailSentAt'] = stamp(datetime.fromtimestamp(int(m['internalDate'])/1000,timezone.utc))
                    new_state='sent_verified' if ok else 'sent_unverified'
                    touch_data.update(state=new_state,checks=json.dumps(checks))
                    db.put_item('touch', f"{item['id']}:{step}", touch_data, state=new_state, recipient_email=item['email'])
                    row.update(status=new_state,gmailMessageId=sent['id'],gmailThreadId=sent['threadId'])
                    daily+=1;weekly+=1;sent_this_run+=1
                    if not ok:
                        unknown+=1
                except Exception as e:
                    from outbound_sender_guard import SenderGuardBlocked
                    if isinstance(e,SenderGuardBlocked) and not e.write_attempted:
                        if touch_data.get('state')=='pending' and touch_data.get('gmail_id') is None:
                            db.delete_item('touch', f"{item['id']}:{step}")
                        if step=='initial':arm_counts[variant]-=1
                        row.update(status='sender_preflight_blocked',blockingReasons=[str(e)])
                    else:
                        row.update(status='send_effect_unknown',errorType=type(e).__name__)
                        unknown+=1
        decision.append(row)
    all_touches = db.list_items('touch')
    all_replies = db.list_items('reply')
    counts={s:sum(x['status']==s for x in decision) for s in sorted({x['status'] for x in decision})}
    funnel={k:len({str(r['item']) for r in all_replies if (r.get('kind_value') or r.get('kind'))==kind}) for k,kind in [('programmeRequestedCompanies','programme_requested'),('interestCompanies','qualified_interest'),('qualifiedNeedCompanies','qualified_need')]}
    funnel['programmeDeliveredCompanies']=len({str(x['item']) for x in all_touches if x.get('step')=='programme' and x.get('state')=='sent_verified'})
    funnel.update(meetingsConfirmed=None,conferencesBooked=None,bookingEvidenceAvailable=False)
    report={'generatedAt':stamp(t),'ok':not danger and not unknown,'capabilityId':c['campaignId'],'campaignId':c['campaignId'],'status':'active' if c['activation']=='active' and not danger and not unknown else 'prepared_or_paused','externalSendsThisRun':counts.get('sent_verified',0),'verifiedSendsTotal':sum(1 for x in all_touches if x.get('state')=='sent_verified'),'qualifiedCompanies':funnel['qualifiedNeedCompanies'] if copy_version else funnel['interestCompanies'],'counts':counts,'decisions':decision,'learning':learning,'summary':f'Scottish conference: {len(c["items"])} audience contacts, {counts.get("sent_verified",0)} verified sends this run; qualified responses drive learning','blockingReasons':(['unknown_gmail_effect'] if unknown else [])+(['complaint_or_delivery_failure'] if danger else []),'authorizationScopeSha256':c['authorization']['scopeSha256'],'simulation':not apply,'sender':SENDER,'audienceContacts':len(c['items']),'audienceCompanies':len({x['domain'] for x in c['items']}),'qualifiedAudienceContacts':sum(not eligible(x,proofs.get(x['email']),t) for x in c['items']),'qualifiedAudienceCompanies':len({x['domain'] for x in c['items'] if not eligible(x,proofs.get(x['email']),t)}),'dailyTouchCap':c['limits']['dailyTouches'],'weeklyTouchCap':c['limits']['weeklyTouches'],'nextBusinessWindow':'2026-10-01T09:00:00+01:00' if local.date().isoformat()<'2026-10-01' else None}
    report.update(commercialFunnel=funnel, copyVersion=copy_version or 'legacy')
    report.update(hourlyTouchCap=c['limits'].get('hourlyTouches'), minimumSendIntervalSeconds=c['limits'].get('minimumSendIntervalSeconds'), hourlyTouchesUsed=pacing(db,c['limits'],t)['hourlyTouchesUsed'], dailyTouchesUsed=daily, weeklyTouchesUsed=weekly)
    save(root/'campaign-last.json',report)
    target_kind = 'qualified_need' if copy_version else 'qualified_interest'
    save(root/'qualified-leads.json',{'generatedAt':stamp(t),'items':[dict(x, contact=next(i for i in c['items'] if i['id']==x['item'])) for x in all_replies if (x.get('kind_value') or x.get('kind'))==target_kind]})
    if store is None:
        db.close()
    return report

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--apply',action='store_true')
    args=ap.parse_args()
    ROOT.mkdir(parents=True,exist_ok=True)
    with (ROOT/'campaign.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        result=run(apply=args.apply)
        save(OPS_REPORT,result)
        print(json.dumps(result))
    return 0 if result['ok'] else 1

if __name__=='__main__':
    raise SystemExit(main())
