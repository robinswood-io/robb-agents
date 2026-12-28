#!/usr/bin/env python3
from __future__ import annotations
import json
import os
import sys
sys.path.insert(0,"/srv/rbw-agents-oss/scripts")
os.environ.setdefault("RBW_ALLOW_LEGACY_GMAIL_READ", "0")
from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError
import robinswood_flow_v2 as flow
import robinswood_flow_core as c
from outbound_content_guard import is_delivery_challenge
from robinswood_flow_scotland_response_monitor import run_monitor as run_scotland_response_monitor
CHALLENGES=c.OPS/"robinswood-flow-delivery-challenge-queue.json"
_original_classify=flow.classify
_original_crm=flow.crm_action_for_signal
_original_human=flow.human_item

def classify(text:str,frm:str="")->str:
    if is_delivery_challenge(frm,text,""):return "delivery_challenge"
    return _original_classify(text,frm)

def crm_action(a,rec,cls,dry_run=False):
    if rec.get("classification")=="delivery_challenge":
        return {"createTask":False,"createOpportunity":False,"createReferralContact":False,"dryRun":dry_run,"reason":"delivery_challenge_not_business_reply"}
    return _original_crm(a,rec,cls,dry_run)

def human_item(a,mid,cls,extra=None):
    if cls!="delivery_challenge":return _original_human(a,mid,cls,extra)
    q=c.load(CHALLENGES,{"generatedAt":c.now(),"status":"delivery_challenges_separated","automaticResponseAllowed":False,"items":[]})
    aid="flow-delivery:"+mid
    if not any(x.get("action_id")==aid for x in q.get("items") or []):q.setdefault("items",[]).append({"action_id":aid,"accountKey":a.get("key"),"sourceMessageId":mid,"classification":"delivery_challenge","status":"no_business_reply_no_auto_response","createdAt":c.now()})
    q["generatedAt"]=c.now();c.save(CHALLENGES,q)

flow.classify=classify
flow.crm_action_for_signal=crm_action
flow.human_item=human_item


def fetch_replies_sovereign(limit: int = 100) -> list[dict[str, object]]:
    """Lit les réponses email depuis PG19 / Orion :4103 (zéro lecture Gmail directe)."""
    try:
        return RbwSovereignDataClient().list_email_artifacts(provider_slug="gmail", limit=limit)
    except SovereignDataError:
        return []


def main() -> int:
    os.environ.setdefault("RBW_ALLOW_LEGACY_GMAIL_READ", "0")
    flow_result = flow.main("reply_router")
    try:
        scotland = run_scotland_response_monitor()
    except Exception as exc:
        scotland = {
            "ok": False,
            "status": "scotland_response_monitor_exception",
            "blockingReasons": ["scotland_response_monitor_exception"],
            "error": str(exc)[:500],
        }
    print(json.dumps({
        "wrapper": "robinswood-flow-reply-router+scotland-response-monitor",
        "flowReturnCode": flow_result,
        "scotland": {
            "ok": scotland.get("ok"),
            "status": scotland.get("status"),
            "counts": scotland.get("counts") or {},
            "blockingReasons": scotland.get("blockingReasons") or [],
            "artifacts": scotland.get("artifacts") or {},
        },
    }, ensure_ascii=False))
    if flow_result not in (0, None):
        return int(flow_result)
    # Scotland monitoring is ancillary and fail-closed: its own report carries the blocker,
    # but a transient Gmail/OAuth issue must not fail the generic reply router.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
