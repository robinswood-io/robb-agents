#!/usr/bin/env python3
"""Unified Orion inbound mail autonomy engine v3: profiles, Calendar freeBusy, noreply/signatures >48h, Work logging."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path('/srv/rbw-agents-oss')
sys.path.insert(0, str(ROOT / 'scripts'))

from lib.agent_runtime import OPS, read_json, write_json_atomic  # noqa: E402
from lib.inbound_mail_classifier import classify_and_decide, header_map  # noqa: E402
from lib.inbound_mail_critic import audit_draft_with_critic  # noqa: E402
from lib.inbound_mail_gmail import (  # noqa: E402
    apply_labels_and_archive, build_reply_mime, create_native_draft, delete_draft,
    ensure_orion_labels, extract_attachment_names, extract_plain_body, get_message, get_thread,
    legacy_gmail_read_enabled, list_existing_drafts_by_thread, list_messages, refresh_gmail_access_token,
    send_reply_message, update_native_draft,
)
from lib.inbound_mail_investigator import build_evidence_pack  # noqa: E402
from lib.inbound_mail_llm_drafter import analyze_and_draft_with_llm, extract_context_body, load_litellm_key, load_openrouter_key  # noqa: E402
from lib.inbound_mail_memory import (  # noqa: E402
    format_memory_for_prompt, get_contact_profile, ingest_orion_learning_events,
    load_contact_memory, record_business_facts, save_contact_memory,
    summarize_contact_profile, summarize_memory_for_hub, update_contact_profile_from_evidence,
)
from lib.inbound_mail_profiles import (  # noqa: E402
    classify_legal_or_vip_mode, detect_client_monitoring_alert, extract_external_action,
    is_noreply_address, is_personal_untouched, resolve_collaborator_tech_project,
)
from lib.inbound_mail_relationships import apply_relationship_engine_hooks, collect_outbound_and_unanswered_signals, export_contacts_snapshot, format_relationship_for_prompt, get_contact_relationship, load_relationships_context
from lib.inbound_mail_runtime import (  # noqa: E402
    build_digest_and_integrations, collect_factual_sources, forwarded_invoice_ids,
    is_automated_bulk_message, load_work_config, now_iso, select_thread_heads, sync_to_work,
)

PIPELINE_VERSION = 'v4_relationship_pulse_sent'
POLICY_PATH = ROOT / 'config' / 'inbound-mail-autonomy-policy.json'
OVERRIDES_PATH = ROOT / 'config' / 'inbound-mail-policy-overrides.json'
STATE_PATH = ROOT / 'state' / 'inbound-mail-autonomy-state.json'
HUB_REPORT_PATH = OPS / 'runtime-v2' / 'email-autonomy-hub-last.json'


def _delete_stale_draft(access: str, state: dict[str, Any], draft_threads: dict[str, str], mid: str, tid: str, dry_run: bool) -> bool:
    old_id = state['draftByMessageId'].pop(mid, None) or draft_threads.pop(tid, None)
    state['draftHashByMessageId'].pop(mid, None)
    if old_id and not dry_run:
        delete_draft(access, str(old_id))
    return bool(old_id)


def run_engine(*, dry_run: bool = False, max_scan: int = 80, max_llm: int = 35) -> dict[str, Any]:
    policy = read_json(POLICY_PATH, {})
    def _load_orion_policy_overrides() -> dict[str, Any]:
        try:
            import urllib.request
            tok_path = Path('/srv/rbw-agents-oss/config/.orion-policies.token')
            if tok_path.exists():
                tok = tok_path.read_text(encoding='utf-8').strip()
                req = urllib.request.Request(
                    'http://164.132.161.150:4103/v1/policies/inbound-mail-policy',
                    headers={'Authorization': f'Bearer {tok}', 'Accept': 'application/json'},
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    payload = json.loads(resp.read().decode('utf-8'))
                    pol = (payload.get('policy') or {}).get('payload_json')
                    if isinstance(pol, dict):
                        return pol
        except Exception:
            pass
        return read_json(OVERRIDES_PATH, {}) if OVERRIDES_PATH.exists() else {}

    overrides = _load_orion_policy_overrides()
    state = read_json(STATE_PATH, {})
    if not isinstance(state, dict):
        state = {}
    for k, default in (
        ('autoRepliesSent', []), ('workSynced', {}), ('draftByMessageId', {}),
        ('draftHashByMessageId', {}), ('llmAnalysisByMessageId', {}), ('closedThreadIds', []),
        ('externalActionsFirstSeen', {}),
    ):
        state.setdefault(k, default)

    contact_memory = load_contact_memory()
    relationships_ctx = load_relationships_context()
    ingested_learning = ingest_orion_learning_events(contact_memory)
    mode = str(overrides.get('mode') or policy.get('mode') or 'observed_draft')
    kill_switch = bool(overrides.get('killSwitch', policy.get('killSwitch', False)))
    observed_started = str(overrides.get('observedDraftStartedAt') or policy.get('observedDraftStartedAt') or now_iso())
    reply_id = policy.get('replyIdentity') or {}
    from_email = str(reply_id.get('fromEmail') or 'robb@robinswood.io')
    from_name = str(reply_id.get('fromName') or 'Robb — Assistant opérationnel IA Robinswood')
    cc_thibault_addr = str(reply_id.get('ccOnThibaultInbox') or 'thibault@robinswood.io')
    max_auto = int(policy.get('maxAutoSendsPerRun', 5))
    max_drafts = int(policy.get('maxDraftsCreatedPerRun', 30))
    label_names = policy.get('gmailLabels') or {}
    forwarded_ids = forwarded_invoice_ids()
    factual_sources_map = collect_factual_sources()
    work_key, work_base = load_work_config()
    litellm_key, openrouter_key = load_litellm_key(), load_openrouter_key()

    access = refresh_gmail_access_token() if (legacy_gmail_read_enabled() or not dry_run) else ''
    label_ids = ensure_orion_labels(access, label_names) if not dry_run else {k: f'DRY:{v}' for k, v in label_names.items()}
    drafts_by_thread = list_existing_drafts_by_thread(access)
    duplicate_drafts_cleaned = 0
    draft_threads: dict[str, str] = {}
    for tid_key, drows in drafts_by_thread.items():
        if not drows:
            continue
        draft_threads[tid_key] = drows[0]['draftId']
        for extra in drows[1:]:
            if not dry_run:
                try:
                    delete_draft(access, extra['draftId'])
                    duplicate_drafts_cleaned += 1
                except Exception:
                    pass
            else:
                duplicate_drafts_cleaned += 1

    refs = list_messages(access, 'in:inbox newer_than:7d', max_results=max_scan)
    full_messages: list[dict[str, Any]] = []
    errors: list[str] = []
    for ref in refs:
        mid = str(ref.get('id') or '')
        if not mid:
            continue
        try:
            full_messages.append(get_message(access, mid, fmt='full'))
        except Exception as exc:
            errors.append(f'fetch:{mid}:{type(exc).__name__}')

    head_messages, collapsed_thread_msgs = select_thread_heads(full_messages)
    pending_drafts: list[dict[str, Any]] = []
    p0_alerts: list[dict[str, Any]] = []
    archived_items: list[dict[str, Any]] = []
    work_receipts: list[dict[str, Any]] = []
    new_auto_sent: list[dict[str, Any]] = []
    external_actions_map: dict[str, dict[str, Any]] = {}
    closed_threads = set(str(t) for t in (state.get('closedThreadIds') or []))
    ext_first_seen: dict[str, str] = dict(state.get('externalActionsFirstSeen') or {})
    counts = {
        'scanned': len(full_messages), 'pendingDrafts': 0, 'autoReplied': 0, 'p0Active': 0,
        'archivedNoise': 0, 'archivedSystem': 0, 'invoicesRouted': 0, 'workSynced': 0,
        'llmCalls': 0, 'llmNoReplyArchived': 0, 'llmDraftsUpdated': 0, 'arbitrationsPending': 0,
        'duplicateDraftsCleaned': duplicate_drafts_cleaned + collapsed_thread_msgs,
        'learningEventsApplied': ingested_learning, 'externalActionsPending': 0,
        'signaturesOverdue48h': 0, 'personalUntouched': 0, 'alreadyRepliedSkipped': 0,
        'businessFactsLogged': 0, 'errors': len(errors),
    }
    draft_actions = overrides.get('draftActions') if isinstance(overrides.get('draftActions'), dict) else {}
    auto_sent_this_run = drafts_created_this_run = llm_calls_this_run = 0
    thread_cache: dict[str, list[dict[str, Any]]] = {}
    sent_cache: dict[str, list[dict[str, Any]]] = {}
    sellsy_cache: dict[str, dict[str, Any]] = {}
    memory_cache: dict[str, dict[str, Any]] = {}
    work_cache: dict[str, dict[str, Any]] = {}
    busy_cache: dict[str, list[dict[str, str]]] = {}
    seen_draft_threads: set[str] = set()

    for msg in head_messages:
        mid = str(msg.get('id') or '')
        if not mid:
            continue
        try:
            headers = header_map(msg)
            payload = msg.get('payload') or {}
            body_text = extract_plain_body(payload)
            attachments = extract_attachment_names(payload)
            item = classify_and_decide(msg, headers, body_text, policy, overrides, forwarded_ids, factual_sources_map)
            decision, tid = str(item['decision']), str(item['threadId'])
            sender_email, domain = str(item['from']), str(item['domain'])
            lbl_id = label_ids.get(str(item.get('labelKey') or ''), '')

            if mid in draft_actions:
                action_status = draft_actions[mid].get('status')
                if not dry_run and action_status in {'approved_sent', 'rejected_archived'}:
                    apply_labels_and_archive(access, mid, [label_ids.get('autoReplied' if action_status == 'approved_sent' else 'system', lbl_id)], archive_and_read=True)
                continue

            # Guard 1: Personal/home/family untouched (never drafted, never archived)
            if is_personal_untouched(str(item['subject']), body_text, policy):
                if _delete_stale_draft(access, state, draft_threads, mid, tid, dry_run):
                    counts['duplicateDraftsCleaned'] += 1
                counts['personalUntouched'] += 1
                continue

            # Guard 2: Never create a draft to noreply@; deduplicate signatures/forms into externalActions
            if is_noreply_address(sender_email):
                if _delete_stale_draft(access, state, draft_threads, mid, tid, dry_run):
                    counts['duplicateDraftsCleaned'] += 1
                ext = extract_external_action(msg=msg, headers=headers, body_text=body_text, sender_email=sender_email, domain=domain, received_at_iso=str(item['receivedAt']), policy=policy, project_slug=item.get('projectSlug'))
                if ext:
                    dk = ext['docKey']
                    if dk in ext_first_seen:
                        ext = extract_external_action(msg=msg, headers=headers, body_text=body_text, sender_email=sender_email, domain=domain, received_at_iso=str(item['receivedAt']), policy=policy, project_slug=item.get('projectSlug'), first_seen_iso=ext_first_seen[dk]) or ext
                    else:
                        ext_first_seen[dk] = ext['firstSeenAt']
                    if dk in external_actions_map:
                        external_actions_map[dk]['reminderCount'] += 1
                        if ext['lastSeenAt'] > external_actions_map[dk]['lastSeenAt']:
                            external_actions_map[dk]['lastSeenAt'], external_actions_map[dk]['actionUrl'] = ext['lastSeenAt'], (ext['actionUrl'] or external_actions_map[dk]['actionUrl'])
                    else:
                        external_actions_map[dk] = ext
                    if not dry_run:
                        apply_labels_and_archive(access, mid, [label_ids.get('system', lbl_id)], archive_and_read=True)
                    archived_items.append({'messageId': mid, 'from': sender_email, 'subject': item['subject'], 'category': 'external_action', 'reason': f"noreply_dedup:{ext['kind']}", 'summaryFr': f"Action externe ({ext['kind']}) dédupliquée.", 'businessFactsLogged': False, 'receivedAt': item['receivedAt']})
                    counts['archivedSystem'] += 1
                else:
                    if not dry_run:
                        apply_labels_and_archive(access, mid, [label_ids.get('noise', lbl_id)], archive_and_read=True)
                    archived_items.append({'messageId': mid, 'from': sender_email, 'subject': item['subject'], 'category': 'noise', 'reason': 'noreply_no_reply', 'summaryFr': None, 'businessFactsLogged': False, 'receivedAt': item['receivedAt']})
                    counts['archivedNoise'] += 1
                continue

            # Guard 3: Client monitoring alerts (non-P0) -> Work sync + archive + digest
            mon = detect_client_monitoring_alert(sender_email, str(item['subject']), body_text, item.get('projectSlug'))
            if mon and decision != 'alert_p0':
                _delete_stale_draft(access, state, draft_threads, mid, tid, dry_run)
                item['summaryFr'] = f"Alerte monitoring {'résolue' if mon['resolved'] else 'active'} ({mon.get('projectSlug') or domain}) : {item['subject']}"[:240]
                if item.get('projectSlug'):
                    ws = sync_to_work(item, work_key, work_base, dry_run)
                    work_receipts.append({'messageId': mid, 'projectSlug': item['projectSlug']} | ws)
                    if ws.get('status') == 'synced':
                        state['workSynced'][mid], counts['workSynced'] = now_iso(), counts['workSynced'] + 1
                if not dry_run:
                    record_business_facts(contact_memory, email=sender_email, summary_fr=item['summaryFr'], facts=[], project_slug=item.get('projectSlug'), now_iso=now_iso())
                    apply_labels_and_archive(access, mid, [label_ids.get('system', lbl_id)], archive_and_read=True)
                archived_items.append({'messageId': mid, 'from': sender_email, 'subject': item['subject'], 'category': 'client_monitoring', 'reason': 'monitoring_alert_synced_work', 'summaryFr': item['summaryFr'], 'businessFactsLogged': True, 'receivedAt': item['receivedAt']})
                counts['businessFactsLogged'], counts['archivedSystem'] = counts['businessFactsLogged'] + 1, counts['archivedSystem'] + 1
                continue

            if tid in closed_threads and decision in {'create_draft', 'auto_reply'}:
                if not dry_run:
                    apply_labels_and_archive(access, mid, [label_ids.get('system', lbl_id)], archive_and_read=True)
                counts['archivedSystem'] += 1
                continue

            # Profile overlays: internal collaborator (Cindy tech) & legal/VIP handover
            behavioral_profile: str | None = None
            collab = resolve_collaborator_tech_project(sender_email, str(item['subject']), body_text, policy)
            if collab:
                item['category'] = collab['category']
                item['projectSlug'] = collab['projectSlug']
                item['projectLabel'] = collab['projectLabel']
                behavioral_profile = collab['behavioralProfile']
                if decision == 'archive_noise':
                    decision = 'create_draft'
            else:
                legal_mode = classify_legal_or_vip_mode(sender_email, domain, str(item['subject']), body_text, attachments, policy)
                if legal_mode:
                    behavioral_profile = legal_mode
                    item['category'] = 'vip_sensitive'
                    if decision in {'auto_reply', 'create_draft'}:
                        decision = 'create_draft'
                        item['eligibleForAutoWhenLive'] = False
                        item['labelKey'] = 'needsReview'
                        lbl_id = label_ids.get('needsReview', lbl_id)

            summary_fr = intent = contact_mem_summary = None
            reply_mode = 'full_factual_reply'
            key_points: list[str] = []
            needs_human: list[str] = []
            rel_ctx: dict[str, Any] | None = None
            draft_source = 'deterministic_fallback'
            evidence_pack: dict[str, Any] | None = None
            critic_res: dict[str, Any] | None = None
            arbitration_info: dict[str, Any] | None = None

            if decision in {'create_draft', 'auto_reply'}:
                profile = get_contact_profile(contact_memory, sender_email)
                reg_override = (collab or {}).get('register') or (profile or {}).get('registerOverride')
                evidence_pack = build_evidence_pack(
                    access=access, msg=msg, headers=headers, body_text=body_text, item=item,
                    runtime_sources=factual_sources_map, work_api_key=work_key, work_base_url=work_base,
                    contact_register_override=reg_override, thread_cache=thread_cache, sent_cache=sent_cache,
                    sellsy_cache=sellsy_cache, memory_cache=memory_cache, work_cache=work_cache,
                    busy_cache=busy_cache, policy=policy,
                )
                # Guard 5: Thread already replied to by Thibault or Robb -> skip redundant draft!
                if evidence_pack.get('lastMessageIsOwn'):
                    _delete_stale_draft(access, state, draft_threads, mid, tid, dry_run)
                    logged = False
                    if item.get('projectSlug'):
                        item['summaryFr'] = f"Déjà répondu par Thibault/Robb : {item['subject']}"[:220]
                        ws = sync_to_work(item, work_key, work_base, dry_run)
                        work_receipts.append({'messageId': mid, 'projectSlug': item['projectSlug']} | ws)
                        if not dry_run:
                            record_business_facts(contact_memory, email=sender_email, summary_fr=item['summaryFr'], facts=[], project_slug=item.get('projectSlug'), now_iso=now_iso())
                        logged = True
                        counts['businessFactsLogged'] += 1
                    if not dry_run:
                        apply_labels_and_archive(access, mid, [label_ids.get('system', lbl_id)], archive_and_read=True)
                    archived_items.append({'messageId': mid, 'from': sender_email, 'subject': item['subject'], 'category': item['category'], 'reason': 'already_replied_by_owner_or_robb', 'summaryFr': item.get('summaryFr'), 'businessFactsLogged': logged, 'receivedAt': item['receivedAt']})
                    counts['alreadyRepliedSkipped'] += 1
                    counts['archivedSystem'] += 1
                    continue

                if evidence_pack.get('isForward'):
                    item['replyTo'] = sender_email
                rel_ctx = get_contact_relationship(relationships_ctx, sender_email)
                memory_text = '\n'.join(x for x in [format_memory_for_prompt(profile, list(contact_memory.get('globalLearnedRules') or [])), format_relationship_for_prompt(rel_ctx)] if x)
                contact_mem_summary = summarize_contact_profile(profile)
                content_hash = hashlib.sha256(
                    f"{PIPELINE_VERSION}|{behavioral_profile}|{item['subject']}|{body_text[:4000]}|{evidence_pack.get('detectedRegister')}|{len(evidence_pack.get('calendarSlots') or [])}|{bool(contact_mem_summary)}".encode('utf-8')
                ).hexdigest()[:16]
                cached = state['llmAnalysisByMessageId'].get(mid)
                llm_res: dict[str, Any] | None = None
                if isinstance(cached, dict) and cached.get('version') == PIPELINE_VERSION and cached.get('contentHash') == content_hash and isinstance(cached.get('result'), dict):
                    llm_res = dict(cached['result'])
                    critic_res = cached.get('critic') if isinstance(cached.get('critic'), dict) else None
                elif (litellm_key or openrouter_key) and llm_calls_this_run < max_llm:
                    llm_calls_this_run += 1
                    counts['llmCalls'] += 1
                    try:
                        llm_res = analyze_and_draft_with_llm(
                            sender_name=str(item['fromName']), sender_email=sender_email,
                            subject=str(item['subject']), body_text=body_text, snippet=str(item['snippet']),
                            attachments=attachments, project_slug=item['projectSlug'],
                            detected_lang=str(item.get('language') or 'fr'), category=str(item['category']),
                            policy=policy, evidence_pack=evidence_pack, memory_text=memory_text,
                            behavioral_profile=behavioral_profile, litellm_key=litellm_key, openrouter_key=openrouter_key,
                        )
                        if llm_res:
                            critic_res = audit_draft_with_critic(
                                llm_res, evidence_pack,
                                {
                                    'subject': item['subject'], 'from': sender_email, 'replyTo': item['replyTo'],
                                    'bodyExcerpt': extract_context_body(str(item['subject']), body_text, str(item['snippet'])),
                                    'eligibleForAutoWhenLive': bool(item.get('eligibleForAutoWhenLive', False)),
                                    'behavioralProfile': behavioral_profile,
                                    'relationshipContext': rel_ctx,
                                },
                                policy=policy, litellm_key=litellm_key, openrouter_key=openrouter_key,
                            )
                            if not dry_run:
                                state['llmAnalysisByMessageId'][mid] = {'version': PIPELINE_VERSION, 'contentHash': content_hash, 'result': llm_res, 'critic': critic_res, 'at': now_iso()}
                    except Exception as llm_exc:
                        errors.append(f'llm:{mid}:{type(llm_exc).__name__}:{str(llm_exc)[:80]}')
                        llm_res = None

                if llm_res:
                    item['language'], item['confidence'] = llm_res['language'], llm_res['confidence']
                    summary_fr, intent = llm_res.get('summaryFr') or None, llm_res.get('intent') or None
                    reply_mode = str(llm_res.get('replyMode') or 'full_factual_reply')
                    key_points = list(llm_res.get('keyPoints') or [])
                    needs_human = list(llm_res.get('needsHumanInput') or [])
                    draft_source = str(llm_res.get('draftSource') or 'llm')
                    arbitration_info = llm_res.get('arbitration') if isinstance(llm_res.get('arbitration'), dict) else None
                    item['summaryFr'] = summary_fr
                    decision = apply_relationship_engine_hooks(item=item, llm_res=llm_res, rel_ctx=rel_ctx, decision=decision, sender_email=sender_email, tid=tid, mid=mid, behavioral_profile=behavioral_profile, dry_run=dry_run)
                    never_archive = bool((collab or {}).get('neverArchiveWithoutReply')) or behavioral_profile in {'vip_handover_ack_draft_only', 'legal_invoice_agent_handoff'}

                    if reply_mode == 'commercial_solicitation_decline' and is_automated_bulk_message(headers, sender_email):
                        decision, item['labelKey'], item['reason'] = 'archive_noise', 'noise', 'bulk_header_guard_no_reply'
                        item['decision'], lbl_id = decision, label_ids.get('noise', lbl_id)
                    elif reply_mode == 'no_reply_needed_archive' and not never_archive and not item.get('senderRule') and item.get('category') != 'vip_sensitive':
                        decision, item['labelKey'], item['reason'] = 'archive_system', 'system', f"llm_no_reply:{intent or 'closed'}"
                        item['decision'], lbl_id = decision, label_ids.get('system', lbl_id)
                        counts['llmNoReplyArchived'] += 1
                    else:
                        if llm_res.get('replyBody'):
                            item['proposedReply'] = llm_res['replyBody']
                        if reply_mode in {'polite_decline_close', 'commercial_solicitation_decline'} and not never_archive and item.get('category') != 'vip_sensitive':
                            if mode == 'auto_first_live' and not kill_switch:
                                decision = 'auto_reply'
                            else:
                                item['eligibleForAutoWhenLive'] = True
                        if item.get('category') == 'vip_sensitive' or behavioral_profile in {'vip_handover_ack_draft_only', 'legal_invoice_agent_handoff'} or reply_mode == 'pure_arbitration_draft_only':
                            item['eligibleForAutoWhenLive'] = False
                            decision = 'create_draft'
                        if critic_res and critic_res.get('verdict') == 'downgraded_to_draft':
                            item['eligibleForAutoWhenLive'] = False
                            if decision == 'auto_reply':
                                decision, item['reason'] = 'create_draft', 'critic_downgraded_to_draft'
                        if decision == 'auto_reply' and (llm_res.get('rule48Sensitive') or reply_mode == 'pure_arbitration_draft_only'):
                            decision, item['labelKey'], item['reason'] = 'create_draft', 'needsReview', str(llm_res.get('rule48Reason') or 'llm_human_decision_required')
                            item['decision'], lbl_id = decision, label_ids.get('needsReview', lbl_id)

                    if not dry_run:
                        update_contact_profile_from_evidence(contact_memory, email=sender_email, sender_name=str(item['fromName']), subject=str(item['subject']), project_slug=item['projectSlug'], lang=str(item['language']), evidence_pack=evidence_pack, now_iso=now_iso())

            if decision == 'alert_p0':
                inc_key = hashlib.sha256(f"{item['reason']}:{domain}:{item['subject'][:60]}".encode()).hexdigest()[:16]
                p0_alerts.append({'incidentKey': f'p0-{inc_key}', 'messageId': mid, 'threadId': tid, 'from': sender_email, 'subject': item['subject'], 'reason': item['reason'], 'summary': item.get('p0Summary', item['subject']), 'receivedAt': item['receivedAt'], 'gmailUrl': item['gmailUrl'], 'projectSlug': item['projectSlug']})
                counts['p0Active'] += 1
                if not dry_run and lbl_id not in (msg.get('labelIds') or []):
                    apply_labels_and_archive(access, mid, [lbl_id], archive_and_read=False)

            elif decision in {'archive_noise', 'archive_system', 'archive_invoice'}:
                _delete_stale_draft(access, state, draft_threads, mid, tid, dry_run)
                logged = False
                if decision == 'archive_system' and (item.get('projectSlug') or item.get('category') in {'client_active', 'internal_collaborator'}) and (summary_fr or key_points):
                    if item.get('projectSlug'):
                        ws = sync_to_work(item, work_key, work_base, dry_run)
                        work_receipts.append({'messageId': mid, 'projectSlug': item['projectSlug']} | ws)
                        if ws.get('status') == 'synced':
                            state['workSynced'][mid] = now_iso()
                            counts['workSynced'] += 1
                    if not dry_run:
                        record_business_facts(contact_memory, email=sender_email, summary_fr=summary_fr or '', facts=key_points, project_slug=item.get('projectSlug'), now_iso=now_iso())
                    logged = True
                    counts['businessFactsLogged'] += 1
                if not dry_run:
                    apply_labels_and_archive(access, mid, [lbl_id], archive_and_read=True)
                archived_items.append({'messageId': mid, 'from': sender_email, 'subject': item['subject'], 'category': item['category'], 'reason': item['reason'], 'summaryFr': summary_fr, 'businessFactsLogged': logged, 'receivedAt': item['receivedAt']})
                counts['archivedNoise' if decision == 'archive_noise' else ('invoicesRouted' if decision == 'archive_invoice' else 'archivedSystem')] += 1

            elif decision == 'auto_reply' and auto_sent_this_run < max_auto:
                raw_b64 = build_reply_mime(from_email=from_email, from_name=from_name, to_email=item['replyTo'], cc_email=cc_thibault_addr if item['ccThibault'] else None, subject=item['subject'], body_text=item['proposedReply'], in_reply_to=headers.get('message-id'), references=headers.get('references'))
                if not dry_run:
                    sent = send_reply_message(access, thread_id=tid, raw_b64=raw_b64)
                    apply_labels_and_archive(access, mid, [label_ids.get('autoReplied', lbl_id)], archive_and_read=True)
                    sent_id = sent['id']
                    if reply_mode in {'polite_decline_close', 'commercial_solicitation_decline'}:
                        closed_threads.add(tid)
                        state['closedThreadIds'] = list(closed_threads)[-400:]
                else:
                    sent_id = f'DRY-SENT-{mid}'
                auto_sent_this_run += 1
                counts['autoReplied'] += 1
                new_auto_sent.append({'messageId': mid, 'sentMessageId': sent_id, 'threadId': tid, 'from': from_email, 'to': item['replyTo'], 'cc': cc_thibault_addr if item['ccThibault'] else None, 'subject': item['subject'], 'category': item['category'], 'language': item.get('language', 'fr'), 'intent': intent, 'replyMode': reply_mode, 'summaryFr': summary_fr, 'draftSource': draft_source, 'projectSlug': item['projectSlug'], 'continuityKey': item['continuityKey'], 'bodyPreview': item['proposedReply'][:320], 'sentAt': now_iso(), 'gmailUrl': item['gmailUrl'], 'reason': item['reason'], 'critic': critic_res})

            else:
                if tid in seen_draft_threads:
                    continue
                seen_draft_threads.add(tid)
                draft_id = draft_threads.get(tid) or state['draftByMessageId'].get(mid)
                reply_hash = hashlib.sha256(str(item['proposedReply']).encode('utf-8')).hexdigest()[:16]
                prior_hash = state['draftHashByMessageId'].get(mid)
                needs_create = not draft_id and drafts_created_this_run < max_drafts
                needs_update = bool(draft_id and prior_hash != reply_hash and not str(draft_id).startswith(('DRY-', 'local-')))
                if needs_create or needs_update:
                    raw_b64 = build_reply_mime(from_email=from_email, from_name=from_name, to_email=item['replyTo'], cc_email=cc_thibault_addr if item['ccThibault'] else None, subject=item['subject'], body_text=item['proposedReply'], in_reply_to=headers.get('message-id'), references=headers.get('references'))
                    if not dry_run:
                        if needs_update and draft_id:
                            draft_id = str(update_native_draft(access, str(draft_id), thread_id=tid, raw_b64=raw_b64).get('id') or draft_id)
                            counts['llmDraftsUpdated'] += 1
                        else:
                            draft_id = str(create_native_draft(access, thread_id=tid, raw_b64=raw_b64).get('id') or '')
                        if draft_id:
                            state['draftByMessageId'][mid], state['draftHashByMessageId'][mid], draft_threads[tid] = draft_id, reply_hash, draft_id
                    else:
                        draft_id = draft_id or f'DRY-DRAFT-{mid}'
                    drafts_created_this_run += 1
                if not dry_run and lbl_id not in (msg.get('labelIds') or []):
                    apply_labels_and_archive(access, mid, [lbl_id], archive_and_read=False)
                work_sync = None
                if item.get('projectSlug') and mid not in state['workSynced']:
                    work_sync = sync_to_work(item, work_key, work_base, dry_run)
                    work_receipts.append({'messageId': mid, 'projectSlug': item['projectSlug']} | work_sync)
                    if work_sync.get('status') == 'synced':
                        state['workSynced'][mid] = now_iso()
                        counts['workSynced'] += 1
                if arbitration_info and arbitration_info.get('required'):
                    counts['arbitrationsPending'] += 1
                pending_drafts.append({
                    'draftId': draft_id or f'local-{mid}', 'messageId': mid, 'threadId': tid, 'from': sender_email,
                    'fromName': item['fromName'], 'to': item['replyTo'], 'cc': cc_thibault_addr if item['ccThibault'] else None,
                    'domain': domain, 'subject': item['subject'], 'snippet': item['snippet'], 'category': item['category'],
                    'behavioralProfile': behavioral_profile, 'language': item.get('language', 'fr'), 'intent': intent,
                    'replyMode': reply_mode, 'summaryFr': summary_fr, 'keyPoints': key_points, 'needsHumanInput': needs_human,
                    'draftSource': draft_source, 'projectSlug': item['projectSlug'], 'projectLabel': item['projectLabel'],
                    'continuityKey': item['continuityKey'], 'factualSources': item['factualSources'], 'reasonForDraft': item['reason'],
                    'eligibleForAutoWhenLive': bool(item.get('eligibleForAutoWhenLive', False)),
                    'confidence': float(item.get('confidence', 0.0)), 'proposedReply': item['proposedReply'],
                    'receivedAt': item['receivedAt'], 'gmailUrl': item['gmailUrl'], 'senderRule': item.get('senderRule'),
                    'workSyncStatus': (work_sync or {}).get('status') or ('synced' if mid in state['workSynced'] else 'none'),
                    'threadMessageCount': int((evidence_pack or {}).get('threadMessageCount', 1)),
                    'evidenceSources': list((evidence_pack or {}).get('evidenceSources') or []),
                    'calendarSlots': list((evidence_pack or {}).get('calendarSlots') or []),
                    'attachmentsRead': [str(a.get('filename')) for a in ((evidence_pack or {}).get('attachmentsRead') or [])],
                    'detectedRegister': str((evidence_pack or {}).get('detectedRegister') or 'vous'),
                    'contactMemorySummary': contact_mem_summary, 'isForward': bool((evidence_pack or {}).get('isForward', False)),
                    'critic': critic_res, 'arbitration': arbitration_info, 'relationship': rel_ctx,
                })
                counts['pendingDrafts'] += 1
        except Exception as exc:
            counts['errors'] += 1
            errors.append(f'{mid}:{type(exc).__name__}:{str(exc)[:120]}')

    external_actions = sorted(external_actions_map.values(), key=lambda x: (not x['overdue48h'], x['kind'] != 'signature_request', -x['ageHours']))
    counts['externalActionsPending'] = len(external_actions)
    counts['signaturesOverdue48h'] = sum(1 for e in external_actions if e.get('kind') == 'signature_request' and e.get('overdue48h'))
    state['externalActionsFirstSeen'] = dict(list(ext_first_seen.items())[-300:])
    state['autoRepliesSent'] = (new_auto_sent + list(state.get('autoRepliesSent') or []))[:100]
    state['lastRunAt'] = now_iso()
    for map_key in ('draftByMessageId', 'draftHashByMessageId', 'llmAnalysisByMessageId'):
        if len(state[map_key]) > 600:
            state[map_key] = {k: state[map_key][k] for k in list(state[map_key].keys())[-450:]}

    digest_status, integrations = build_digest_and_integrations()
    hub = {
        'contractVersion': 'orion-email-autonomy-hub-v1', 'pipelineVersion': PIPELINE_VERSION, 'generatedAt': now_iso(),
        'dryRun': dry_run, 'mode': mode, 'killSwitch': kill_switch, 'observedDraftStartedAt': observed_started,
        'counts': counts, 'pendingDrafts': pending_drafts[:60], 'autoRepliesSent': state['autoRepliesSent'][:60],
        'p0Alerts': p0_alerts[:30], 'externalActions': external_actions[:40], 'classifiedAndArchived': archived_items[:80],
        'workSyncReceipts': work_receipts[:50], 'learningSummary': summarize_memory_for_hub(contact_memory),
        'digestStatus': digest_status, 'integrations': integrations, 'errors': errors[:30],
    }
    if not dry_run:
        try:
            rel_out = collect_outbound_and_unanswered_signals(
                access, list_messages_fn=list_messages, get_message_fn=get_message, get_thread_fn=get_thread,
                contacts_by_email=contact_memory.get('contacts') if isinstance(contact_memory.get('contacts'), dict) else {},
            )
            counts['outboundSentRecorded'] = rel_out['outboundSentRecorded']
            counts['unansweredFollowupsRecorded'] = rel_out['unansweredFollowupsRecorded']
        except Exception as rel_exc:
            errors.append(f'rel_outbound:{type(rel_exc).__name__}:{str(rel_exc)[:80]}')
        save_contact_memory(contact_memory)
        export_contacts_snapshot(contact_memory)
        write_json_atomic(STATE_PATH, state)
        write_json_atomic(HUB_REPORT_PATH, hub)
    return hub


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--max-scan', type=int, default=80)
    parser.add_argument('--max-llm', type=int, default=35)
    args = parser.parse_args()
    res = run_engine(dry_run=args.dry_run, max_scan=max(1, min(150, args.max_scan)), max_llm=max(0, min(100, args.max_llm)))
    print(json.dumps({'ok': res['counts']['errors'] == 0, 'mode': res['mode'], 'killSwitch': res['killSwitch'], 'dryRun': res['dryRun'], 'counts': res['counts'], 'errors': res['errors'][:5]}, ensure_ascii=False))
    return 0 if res['counts']['errors'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
