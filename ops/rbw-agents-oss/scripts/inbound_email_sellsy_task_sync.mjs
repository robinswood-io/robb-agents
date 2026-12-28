#!/usr/bin/env node
import fs from 'fs';

const WS = '/home/craft/.craft-agent/workspaces/my-workspace-2';
const CAM = `${WS}/campaigns`;
const OPS = `${CAM}/ops`;
const RESPONSE_LOG = `${CAM}/response-log.json`;
const STATE_PATH = `${OPS}/inbound-email-sellsy-task-state.json`;
const REPORT_JSON = `${OPS}/inbound-email-sellsy-task-sync-last.json`;
const REPORT_MD = `${OPS}/inbound-email-sellsy-task-sync-last.md`;
const CONTROL_LOG = `${CAM}/campaign-control-log.jsonl`;
const SOURCE_SCRIPT = '/srv/rbw-agents-oss/scripts/sellsy_tenders_sync_real.mjs';
const SELLSY_BASE_URL = 'https://api.sellsy.com/v2';
const DEFAULT_STAFF_ID = 134086;
const TASK_LABEL_ID = 3107781;

let accessToken = null;
let tokenExpiry = null;

function nowIso() { return new Date().toISOString(); }
function ensureDir(path) { fs.mkdirSync(path, { recursive: true }); }
function readJson(path, fallback) {
  try { return JSON.parse(fs.readFileSync(path, 'utf8')); } catch { return fallback; }
}
function writeJson(path, data) {
  ensureDir(path.substring(0, path.lastIndexOf('/')));
  fs.writeFileSync(path, JSON.stringify(data, null, 2) + '\n');
}
function appendJsonl(path, payload) {
  ensureDir(path.substring(0, path.lastIndexOf('/')));
  fs.appendFileSync(path, JSON.stringify(payload) + '\n');
}
function loadSecretEnvFile(file = '/srv/rbw-agents-oss/config/secrets/ao-sellsy.env') {
  try {
    const txt = fs.readFileSync(file, 'utf8');
    for (const raw of txt.replaceAll(String.fromCharCode(13), '').split(String.fromCharCode(10))) {
      const line = raw.trim();
      if (!line || line.startsWith('#') || !line.includes('=')) continue;
      const idx = line.indexOf('=');
      const key = line.slice(0, idx).trim();
      let value = line.slice(idx + 1).trim();
      if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) value = value.slice(1, -1);
      if (key && process.env[key] === undefined) process.env[key] = value;
    }
  } catch (_) {}
}
loadSecretEnvFile();
function requiredEnv(name) {
  const value = process.env[name];
  if (!value) throw new Error(`Missing required secret/env ${name}`);
  return value;
}
// Selftests must run in isolated CI/Temporal contexts without real Sellsy credentials.
// Production paths still fail closed via requiredEnv before any Sellsy API call.
const SELLSY_CLIENT_ID = process.env.INBOUND_EMAIL_SELLSY_SELFTEST === '1' ? 'selftest' : requiredEnv('SELLSY_CLIENT_ID');
const SELLSY_CLIENT_SECRET = process.env.INBOUND_EMAIL_SELLSY_SELFTEST === '1' ? 'selftest' : requiredEnv('SELLSY_CLIENT_SECRET');

async function authenticateSellsy() {
  const response = await fetch('https://login.sellsy.com/oauth2/access-tokens', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ grant_type: 'client_credentials', client_id: SELLSY_CLIENT_ID, client_secret: SELLSY_CLIENT_SECRET }),
  });
  if (!response.ok) throw new Error(`Sellsy OAuth failed: ${response.status} ${await response.text()}`);
  const data = await response.json();
  accessToken = data.access_token;
  tokenExpiry = Date.now() + ((data.expires_in || 3600) * 1000);
}
async function ensureSellsyToken() {
  if (!accessToken || !tokenExpiry || Date.now() >= tokenExpiry - 60_000) await authenticateSellsy();
}
async function sellsyRequest(endpoint, method = 'GET', body = null) {
  await ensureSellsyToken();
  const response = await fetch(`${SELLSY_BASE_URL}${endpoint}`, {
    method,
    headers: { Authorization: `Bearer ${accessToken}`, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await response.text();
  if (!response.ok) throw new Error(`Sellsy API error ${response.status} on ${endpoint}: ${text}`);
  return text ? JSON.parse(text) : {};
}
function filterResponseLogRows(payload) {
  const rows = Array.isArray(payload) ? payload : (payload?.responses || []);
  return rows.filter(r => r && r.source === 'gmail-triage' && (r.gmailMessageId || r.id) && r.from);
}
function rowsOfResponseLog() {
  return filterResponseLogRows(readJson(RESPONSE_LOG, { responses: [] }));
}
function normalizeEmail(value) {
  return String(value || '').replace(/^mailto:/i, '').trim().toLowerCase();
}
function parseSender(value) {
  const raw = String(value || '').trim();
  const m = raw.match(/^(.*?)\s*<([^>]+)>$/);
  const email = normalizeEmail(m ? m[2] : raw);
  const name = String(m ? m[1] : '').replace(/^[']|[']$/g, '').replace(/^["]|["]$/g, '').trim();
  const parts = name ? name.split(/\s+/).filter(Boolean) : [];
  if (parts.length > 1) {
    return { raw, email, firstName: parts.slice(0, -1).join(' '), lastName: parts.at(-1) };
  }
  if (parts.length === 1) {
    return { raw, email, firstName: parts[0], lastName: email.split('@')[0] || 'Email entrant' };
  }
  const local = (email.split('@')[0] || '').trim();
  const localTokens = local.split(/[._-]+/).filter(t => /^[a-zà-ÿ]{2,}$/i.test(t));
  if (localTokens.length >= 2) {
    const cap = s => s.charAt(0).toUpperCase() + s.slice(1).toLowerCase();
    return { raw, email, firstName: cap(localTokens[0]), lastName: localTokens.slice(1).map(cap).join(' ') };
  }
  return { raw, email, firstName: 'Contact', lastName: local || 'Email entrant' };
}
function hydrateContactCacheFromState(state) {
  state.contactByEmail = state.contactByEmail || {};
  for (const entry of Object.values(state.taskByMessageId || {})) {
    const related = entry?.relatedContact;
    const email = normalizeEmail(related?.email || parseSender(entry?.from || '').email);
    if (!email || !email.includes('@') || !related?.id) continue;
    if (!state.contactByEmail[email]) {
      state.contactByEmail[email] = { type: 'contact', id: related.id, source: related.source || '/contacts', existing: true, email };
    }
  }
  return state.contactByEmail;
}
async function listEndpointRows(endpoint, maxPages = 12) {
  const out = [];
  for (let page = 1; page <= maxPages; page += 1) {
    const payload = await sellsyRequest(`${endpoint}?limit=100&page=${page}`);
    const rows = Array.isArray(payload) ? payload : (payload.data || payload.items || []);
    out.push(...rows);
    if (!rows.length || rows.length < 100) break;
  }
  return out;
}
async function findContactByEmail(email) {
  if (!email || !email.includes('@')) return null;
  for (const endpoint of ['/contacts', '/individuals']) {
    const rows = await listEndpointRows(endpoint);
    const hit = rows.find(row => String(row.email || '').toLowerCase() === email);
    if (hit) return { type: 'contact', id: hit.id, source: endpoint, existing: true };
  }
  return null;
}
async function createContactForSender(sender) {
  const parsed = parseSender(sender);
  if (!parsed.email || !parsed.email.includes('@')) throw new Error(`invalid_sender_email:${sender}`);
  const payload = { first_name: parsed.firstName.slice(0, 80), last_name: parsed.lastName.slice(0, 80), email: parsed.email };
  const created = await sellsyRequest('/contacts', 'POST', payload);
  const id = created.id || created.data?.id;
  if (!id) throw new Error(`contact_create_missing_id:${JSON.stringify(created).slice(0, 200)}`);
  return { type: 'contact', id, source: '/contacts', existing: false, email: parsed.email };
}
async function findContactViaSearch(email) {
  if (!email || !email.includes('@')) return null;
  const payload = await sellsyRequest('/contacts/search?limit=5', 'POST', { filters: { email } });
  const rows = Array.isArray(payload) ? payload : (payload.data || payload.items || []);
  const exact = rows
    .filter(r => r && r.id && normalizeEmail(r.email) === email)
    .sort((a, b) => Number(a.id) - Number(b.id));
  if (!exact.length) return null;
  return { type: 'contact', id: Number(exact[0].id), source: '/contacts/search', existing: true, email };
}
async function ensureRelatedContact(row, contactCache) {
  const parsed = parseSender(row.from);
  if (contactCache[parsed.email]) return contactCache[parsed.email];
  const histState = readJson(`${OPS}/campaign-history-sellsy-company-sync-state.json`, {});
  const histEntry = histState?.cache?.contactByEmail?.[parsed.email] ?? histState?.contactByEmail?.[parsed.email];
  const histId = typeof histEntry === 'number' ? histEntry : (histEntry && histEntry.id ? Number(histEntry.id) : null);
  if (histId && Number.isFinite(histId)) {
    const related = { type: 'contact', id: histId, source: 'campaign_history_state', existing: true, email: parsed.email };
    contactCache[parsed.email] = related;
    return related;
  }
  if (SELLSY_CLIENT_ID !== 'selftest') {
    const searched = await findContactViaSearch(parsed.email);
    if (searched) {
      contactCache[parsed.email] = searched;
      return searched;
    }
  }
  const related = await createContactForSender(row.from);
  contactCache[parsed.email] = related;
  return related;
}
function dueTomorrowMorning() {
  const d = new Date(Date.now() + 24 * 3600 * 1000);
  d.setUTCHours(8, 0, 0, 0);
  return d.toISOString().replace(/\.000Z$/, '+00:00');
}
const FREE_EMAIL_DOMAINS = new Set([
  'gmail.com', 'googlemail.com', 'outlook.com', 'outlook.fr', 'hotmail.com', 'hotmail.fr',
  'live.com', 'live.fr', 'yahoo.com', 'yahoo.fr', 'wanadoo.fr', 'orange.fr', 'free.fr',
  'sfr.fr', 'laposte.net', 'icloud.com', 'me.com', 'proton.me', 'protonmail.com'
]);
const OPT_OUT_RE = /(?:ne plus (?:me )?contacter|d[eé]sinscri(?:re|ption)|stop prospection|supprimer mes coordonn[eé]es|retirer de votre liste|liste d['’]opposition|\bopt[- ]?out\b|\bunsubscribe\b)/i;

function isExplicitOptOutEmail(row) {
  const action = String(row?.actionType || row?.category || '').toLowerCase();
  if (action === 'unsubscribe' || action === 'opt_out' || action === 'opposition') return true;
  const text = `${row?.subject || ''}\n${row?.response_text || row?.snippet || ''}`;
  return OPT_OUT_RE.test(text);
}

function resolveCompanyIdForEmail(email, syncStatePath = `${OPS}/campaign-history-sellsy-company-sync-state.json`) {
  const norm = normalizeEmail(email);
  if (!norm || !norm.includes('@')) return null;
  const domain = norm.split('@')[1];
  if (!domain || FREE_EMAIL_DOMAINS.has(domain)) return null;
  const syncState = readJson(syncStatePath, {});
  const byDomain = syncState?.cache?.companyByDomain || {};
  const cid = byDomain[domain];
  return cid && Number.isFinite(Number(cid)) ? Number(cid) : null;
}

function ensureGlobalSuppressionForOptOut(email, reason, messageId, suppressionPath = `${CAM}/contact-suppression.json`) {
  const norm = normalizeEmail(email);
  if (!norm || !norm.includes('@')) return false;
  const doc = readJson(suppressionPath, { records: [] });
  const records = Array.isArray(doc.records) ? doc.records : [];
  const blocked = Array.isArray(doc.blockedRecipients) ? doc.blockedRecipients : [];
  const exists = [...records, ...blocked].some(r => normalizeEmail(r?.email || r?.value) === norm && r?.active !== false);
  if (exists) return false;
  records.push({
    email: norm,
    active: true,
    status: 'do_not_contact',
    reason: reason || 'inbound_email_opt_out',
    sourceGmailMessageId: String(messageId || ''),
    campaignId: 'inbound-email-sellsy-task-sync',
    createdAt: nowIso(),
  });
  doc.records = records;
  doc.updatedAt = nowIso();
  writeJson(suppressionPath, doc);
  return true;
}

function priorityOf(row) {
  if (isExplicitOptOutEmail(row)) return 1;
  if (row.category === 'client' && row.confidence === 'high') return 1;
  if ((row.classification || {}).isCritical) return 1;
  return 0;
}
function taskPayload(row, relatedContact, relatedCompanyId = null) {
  const id = row.gmailMessageId || row.id;
  const optOut = isExplicitOptOutEmail(row);
  const titleBase = optOut
    ? `[Opt-out / Opposition] [Email entrant] ${row.subject || 'Sans sujet'}`
    : `[Email entrant] ${row.subject || 'Sans sujet'}`;
  const body = String(row.response_text || row.snippet || '').slice(0, 1800);
  const related = [{ type: 'contact', id: relatedContact.id }];
  if (relatedCompanyId && Number.isFinite(Number(relatedCompanyId))) {
    related.push({ type: 'company', id: Number(relatedCompanyId) });
  }
  const descLines = [
    ...(optOut ? ['[Opt-out / Opposition] Demande explicite de désinscription ou d’opposition détectée — ne plus contacter.'] : []),
    `Message Gmail: ${id}`,
    `Thread: ${row.threadId || 'n/a'}`,
    `From: ${row.from || 'n/a'}`,
    `To: ${row.to || 'n/a'}`,
    `Date: ${row.date || 'n/a'}`,
    `Catégorie: ${row.category || 'n/a'} / ${row.actionType || 'n/a'} / ${row.confidence || 'n/a'}`,
    `Gmail: ${row.gmailUrl || 'n/a'}`,
    '',
    body,
  ];
  return {
    title: titleBase.slice(0, 190),
    description: descLines.join('\n'),
    due_date: dueTomorrowMorning(),
    assigned_staff_ids: [DEFAULT_STAFF_ID],
    label_id: TASK_LABEL_ID,
    priority: priorityOf(row),
    related,
  };
}
function markdown(report) {
  const counts = report.counts || {};
  const lines = [
    `# Inbound Email → Sellsy Task Sync`,
    '',
    `- generatedAt: ${report.generatedAt}`,
    `- totalCandidates: ${counts.totalCandidates ?? counts.candidates ?? 0}`,
    `- pendingBeforeRun: ${counts.pending ?? 0}`,
    `- processedThisRun: ${counts.processedThisRun ?? 0}`,
    `- created: ${counts.created ?? 0}`,
    `- skipped: ${counts.skipped ?? 0}`,
    `- errors: ${counts.errors ?? 0}`,
    `- contactCacheSize: ${counts.contactCacheSize ?? 0}`,
    '',
    '## Created'
  ];
  for (const c of report.created) lines.push(`- ${c.subject} → task ${c.taskId || 'unknown'}`);
  if (!report.created.length) lines.push('- None');
  if (report.errors.length) {
    lines.push('', '## Errors');
    for (const e of report.errors) lines.push(`- ${e.subject || e.messageId}: ${e.error}`);
  }
  return lines.join('\n') + '\n';
}


function isUnrelatableContactError(error) {
  const msg = String(error?.message || '').toLowerCase();
  return msg.includes('adresse email') && (msg.includes('collaborateur') || msg.includes('déjà utilisée') || msg.includes('deja utilisee') || msg.includes('already'));
}
function isRateLimitError(error) {
  const msg = String(error?.message || '').toLowerCase();
  return msg.includes('sellsy api error 429') || msg.includes('quota per minute');
}

function assertSelftest(condition, message) {
  if (!condition) throw new Error(`selftest_failed:${message}`);
}
async function runSelftest() {
  const state = {
    taskByMessageId: {
      msg_existing: {
        from: 'Alice Example <alice@example.com>',
        relatedContact: { type: 'contact', id: 424242, source: '/contacts', existing: false, email: 'alice@example.com' },
      },
    },
    contactByEmail: {},
  };
  hydrateContactCacheFromState(state);
  assertSelftest(state.contactByEmail['alice@example.com']?.id === 424242, 'hydrate_contact_cache_from_task_state');
  const cached = await ensureRelatedContact({ from: 'Alice Example <alice@example.com>' }, state.contactByEmail);
  assertSelftest(cached.id === 424242, 'ensure_related_contact_uses_persistent_cache');
  const parsed = parseSender('Bob Test <mailto:bob@example.org>');
  assertSelftest(parsed.email === 'bob@example.org', 'parse_sender_normalizes_mailto');
  assertSelftest(isExplicitOptOutEmail({ subject: 'Re: Prospection', snippet: 'Merci de ne plus me contacter (RGPD).' }) === true, 'detect_explicit_opt_out_email');
  assertSelftest(isExplicitOptOutEmail({ subject: 'Re: Échange', snippet: 'Oui disponible jeudi prochain à 14h.' }) === false, 'non_opt_out_email_not_flagged');
  const payloadWithCompany = taskPayload(
    { id: 'msg_opt', subject: 'Stop', from: 'Marc <marc@acme.fr>', snippet: 'Merci de me retirer de votre liste.' },
    { id: 77001 },
    88001
  );
  assertSelftest(payloadWithCompany.title.startsWith('[Opt-out / Opposition]'), 'opt_out_task_title_prefixed');
  assertSelftest(payloadWithCompany.related.some(r => r.type === 'company' && r.id === 88001), 'task_payload_links_company_and_contact');
  const parsedBare = parseSender('<francois.scheidegger@chu-lyon.fr>');
  assertSelftest(parsedBare.firstName === 'Francois' && parsedBare.lastName === 'Scheidegger', 'parse_sender_splits_bare_local_name');
  const blankSubjRows = filterResponseLogRows({ responses: [{ id: 'msg_blank_subj', source: 'gmail-triage', from: 'David <david@example.fr>', subject: '' }] });
  assertSelftest(blankSubjRows.length === 1, 'filter_response_log_allows_empty_subject');
  console.log(JSON.stringify({
    ok: true,
    status: 'selftest_passed',
    tests: [
      'hydrate_contact_cache_from_task_state',
      'ensure_related_contact_uses_persistent_cache',
      'parse_sender_normalizes_mailto',
      'detect_explicit_opt_out_email',
      'opt_out_task_title_prefixed',
      'task_payload_links_company_and_contact',
      'parse_sender_splits_bare_local_name',
      'filter_response_log_allows_empty_subject'
    ]
  }));
}

async function main() {
  ensureDir(OPS);
  const state = readJson(STATE_PATH, { taskByMessageId: {} });
  state.taskByMessageId = state.taskByMessageId || {};
  state.contactByEmail = hydrateContactCacheFromState(state);
  const allRows = rowsOfResponseLog();
  const pendingRows = allRows.filter(row => !state.taskByMessageId[String(row.gmailMessageId || row.id)]);
  const rows = pendingRows.slice(0, Number(process.env.INBOUND_EMAIL_SELLSY_MAX_PER_RUN || 12));
  const report = {
    generatedAt: nowIso(),
    contractVersion: 'standard-v1',
    capabilityId: 'inbound-email-sellsy-task-sync',
    ok: true,
    status: 'processed',
    created: [],
    skipped: [],
    errors: [],
    artifacts: { reportJson: REPORT_JSON, reportMd: REPORT_MD, statePath: STATE_PATH, responseLog: RESPONSE_LOG },
    updatedBy: 'inbound-email-sellsy-task-sync',
  };
  for (const row of rows) {
    const messageId = String(row.gmailMessageId || row.id);
    const subjectText = String(row.subject || '').trim() || '(Sans sujet)';
    if (state.taskByMessageId[messageId]) {
      report.skipped.push({ messageId, subject: subjectText, reason: 'already_synced', taskId: state.taskByMessageId[messageId].taskId });
      continue;
    }
    try {
      const relatedContact = await ensureRelatedContact(row, state.contactByEmail);
      const parsedFrom = parseSender(row.from);
      const relatedCompanyId = resolveCompanyIdForEmail(parsedFrom.email);
      if (isExplicitOptOutEmail(row)) {
        ensureGlobalSuppressionForOptOut(parsedFrom.email, 'inbound_email_opt_out', messageId);
      }
      const created = await sellsyRequest('/tasks', 'POST', taskPayload(row, relatedContact, relatedCompanyId));
      const taskId = created.id || created.data?.id || null;
      if (!taskId) throw new Error(`task_create_missing_id:${messageId}`);
      const taskReadback = await sellsyRequest(`/tasks/${taskId}`);
      const taskReadbackId = taskReadback.id || taskReadback.data?.id || null;
      const contactReadback = await sellsyRequest(`/contacts/${relatedContact.id}`);
      const contactReadbackId = contactReadback.id || contactReadback.data?.id || null;
      if (Number(taskReadbackId) !== Number(taskId) || Number(contactReadbackId) !== Number(relatedContact.id)) throw new Error(`sellsy_readback_mismatch:${messageId}`);
      if (relatedContact?.email) state.contactByEmail[normalizeEmail(relatedContact.email)] = relatedContact;
      state.taskByMessageId[messageId] = { taskId, taskReadbackId, contactReadbackId, syncedAt: nowIso(), subject: subjectText, from: row.from, gmailUrl: row.gmailUrl, relatedContact };
      report.created.push({ messageId, taskId, taskReadbackId, contactReadbackId, subject: subjectText, from: row.from, gmailUrl: row.gmailUrl, relatedContact });
    } catch (error) {
      if (isUnrelatableContactError(error)) {
        state.taskByMessageId[messageId] = { skipped: true, reason: 'sender_email_is_duplicate_or_unrelatable_contact', syncedAt: nowIso(), subject: subjectText, from: row.from, gmailUrl: row.gmailUrl };
        report.skipped.push({ messageId, subject: subjectText, from: row.from, reason: 'sender_email_is_duplicate_or_unrelatable_contact' });
      } else if (isRateLimitError(error)) {
        // Do not mark as synced; next scheduled run will retry. Also do not fail Temporal.
        report.skipped.push({ messageId, subject: subjectText, from: row.from, reason: 'sellsy_rate_limited_retry_next_run' });
      } else {
        report.errors.push({ messageId, subject: subjectText, from: row.from, error: error.message });
      }
    }
  }
  const evidenceRows = [...report.created];
  if (!evidenceRows.length) {
    const prior = Object.values(state.taskByMessageId || {}).filter(x => x?.taskId && x?.relatedContact?.id).sort((a,b) => String(b.syncedAt || '').localeCompare(String(a.syncedAt || '')))[0];
    if (prior) {
      try {
        const taskReadback = await sellsyRequest(`/tasks/${prior.taskId}`);
        const contactReadback = await sellsyRequest(`/contacts/${prior.relatedContact.id}`);
        evidenceRows.push({ taskId: prior.taskId, taskReadbackId: taskReadback.id || taskReadback.data?.id, relatedContact: prior.relatedContact, contactReadbackId: contactReadback.id || contactReadback.data?.id, reusedPriorEvidence: true });
      } catch (error) { report.errors.push({ error: `prior_sellsy_readback_failed:${error.message}` }); }
    }
  }
  const objectIds = [...new Set(evidenceRows.flatMap(x => [x.taskId, x.relatedContact?.id]).filter(Boolean).map(String))].sort();
  const verifiedByReadback = evidenceRows.length > 0 && evidenceRows.every(x => Number(x.taskReadbackId) === Number(x.taskId) && Number(x.contactReadbackId) === Number(x.relatedContact?.id));
  report.systemsOfRecord = { classification: 'sellsy', work: { required: false, objectIds: [], verifiedByReadback: false }, sellsy: { required: true, tenant: 'robinswood', objectIds, verifiedByReadback, verifiedAt: nowIso() }, pendingSyncItems: [] };
  report.ok = true;
  report.status = report.errors.length ? 'degraded_non_blocking' : (report.created.length ? 'processed' : 'no_change');
  report.counts = { totalCandidates: allRows.length, pending: pendingRows.length, processedThisRun: rows.length, created: report.created.length, skipped: report.skipped.length, errors: report.errors.length, contactCacheSize: Object.keys(state.contactByEmail || {}).length, sellsyObjectsVerified: verifiedByReadback ? objectIds.length : 0 };
  report.summary = `inbound_email_sellsy_task_sync: total=${allRows.length} pending=${pendingRows.length} processed=${rows.length} created=${report.created.length} skipped=${report.skipped.length} errors=${report.errors.length} contactCache=${report.counts.contactCacheSize}`;
  writeJson(STATE_PATH, state);
  writeJson(REPORT_JSON, report);
  fs.writeFileSync(REPORT_MD, markdown(report));
  appendJsonl(CONTROL_LOG, { timestamp: report.generatedAt, action: report.capabilityId, summary: report.summary, details: { counts: report.counts, reportJson: REPORT_JSON } });
  console.log(JSON.stringify({ ok: report.ok, status: report.status, summary: report.summary, counts: report.counts, artifacts: report.artifacts, systemsOfRecord: report.systemsOfRecord }));
}

const runner = process.env.INBOUND_EMAIL_SELLSY_SELFTEST === '1' ? runSelftest : main;
runner().catch(error => {
  if (process.env.INBOUND_EMAIL_SELLSY_SELFTEST === '1') {
    console.error(error);
    process.exit(1);
  }
  const failure = { generatedAt: nowIso(), capabilityId: 'inbound-email-sellsy-task-sync', ok: false, status: 'failed', summary: `failed: ${error.message}`, counts: { candidates: 0, created: 0, skipped: 0, errors: 1 }, errors: [{ error: error.message }], artifacts: { reportJson: REPORT_JSON, reportMd: REPORT_MD }, updatedBy: 'inbound-email-sellsy-task-sync' };
  writeJson(REPORT_JSON, failure);
  fs.writeFileSync(REPORT_MD, markdown({ ...failure, created: [], errors: failure.errors }));
  console.error(error);
  process.exit(1);
});
