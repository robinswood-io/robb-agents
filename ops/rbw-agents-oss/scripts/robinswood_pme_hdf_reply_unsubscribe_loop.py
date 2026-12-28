#!/usr/bin/env python3
from __future__ import annotations
import base64,json,os,re,sys
from datetime import datetime,timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any
import requests
sys.path.insert(0,"/srv/rbw-agents-oss/scripts")
from outbound_content_guard import CONTRACT_VERSION,is_delivery_challenge
from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError

def legacy_gmail_read_enabled()->bool:
 return os.environ.get("RBW_ALLOW_LEGACY_GMAIL_READ","0").strip().lower() in {"1","true","yes"}
WS=Path("/home/craft/.craft-agent/workspaces/my-workspace-2");OPS=WS/"campaigns/ops";CAM=WS/"campaigns"
CREDS=Path("/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json");TOKENS=Path("/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json")
INBOX=OPS/"robinswood-pme-hdf-reply-inbox.json";SUPPRESSION=CAM/"contact-suppression.json";OUT=OPS/"robinswood-pme-hdf-reply-unsubscribe-loop-last.json";OUT_MD=OPS/"robinswood-pme-hdf-reply-unsubscribe-loop-last.md";LEDGER=OPS/"robinswood-pme-hdf-reply-unsubscribe-loop-ledger.jsonl";STATE=OPS/"robinswood-pme-hdf-reply-unsubscribe-loop-state.json";HUMAN=OPS/"robinswood-pme-hdf-human-reply-action-queue.json";PROPOSALS=OPS/"robinswood-pme-hdf-suppression-proposals.json";CHALLENGES=OPS/"robinswood-pme-hdf-delivery-challenge-queue.json"
SEND_LEDGERS=(OPS/"robinswood-pme-hdf-audited-mailer-ledger.jsonl",OPS/"robinswood-pme-hdf-send-ledger.jsonl",OPS/"robinswood-pme-hdf-audited-dispatch-ledger.jsonl")
BOUNCE_FROM=("mailer-daemon","postmaster","mail delivery subsystem");BOUNCE_BODY=("mail delivery failed","undelivered mail returned to sender","recipient address rejected","delivery status notification","permanent error","final-recipient","status: 5.")
NEG=("unsubscribe","désabonner","desabonner","ne me contactez plus","ne plus me contacter","stop","remove me","opt out","opt-out","pas intéressé","pas interesse","non merci");POS=("intéressé","interesse","ok pour","disponible","rdv","rendez-vous","call","appel","échange","echange","parlons","pourquoi pas","envoyez","dites-m en plus","volontiers","avec plaisir")
CAMPAIGN_ID="robinswood-pme-hdf-dirigeants-2026-06";SENDER="thibault@robinswood.io"
def now():return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
def read(p:Path,d:Any):
 try:return json.loads(p.read_text(encoding="utf-8"))
 except Exception:return d
def write(p:Path,d:Any):p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_name(f".{p.name}.tmp-{os.getpid()}");tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2)+"\n",encoding="utf-8");os.replace(tmp,p)
def email(v):return str(v or "").strip().lower()
def token():
 c=(read(CREDS,{}).get("installed") or {});t=read(TOKENS,{});r=requests.post(c["token_uri"],data={"client_id":c["client_id"],"client_secret":c["client_secret"],"refresh_token":t["refresh_token"],"grant_type":"refresh_token"},timeout=30);r.raise_for_status();return r.json()["access_token"]
def headers(m):return {str(h.get("name") or "").lower():str(h.get("value") or "") for h in ((m.get("payload") or {}).get("headers") or []) if isinstance(h,dict)}
def body(payload):
 texts=[]
 def walk(p):
  mime=str(p.get("mimeType") or "");data=((p.get("body") or {}).get("data"))
  if data and mime in {"text/plain","text/html"}:
   try:
    raw=base64.urlsafe_b64decode(data+"="*((4-len(data)%4)%4)).decode("utf-8","ignore")
    if mime=="text/html":raw=re.sub(r"<br\s*/?>","\n",raw,flags=re.I);raw=re.sub(r"<[^>]+>"," ",raw)
    texts.append(re.sub(r"\s+"," ",raw).strip())
   except Exception:pass
  for x in p.get("parts") or []:walk(x)
 walk(payload or {});return "\n".join(x for x in texts if x)
def nested(row:dict[str,Any],*keys):
 for k in keys:
  if row.get(k):return row[k]
 post=row.get("postSendVerification") or {};meta=post.get("metadata") or {};msg=post.get("message") or {}
 for k in keys:
  if post.get(k):return post[k]
  if meta.get(k):return meta[k]
  if msg.get(k):return msg[k]
 return None
def sent_threads():
 out={}
 for p in SEND_LEDGERS:
  if not p.exists():continue
  for line in p.read_text(encoding="utf-8",errors="ignore").splitlines():
   try:r=json.loads(line)
   except Exception:continue
   if r.get("status") not in {"sent","sent_verified","sent_needs_manual_verification","already_sent_after_verified_lookup"}:continue
   tid=str(nested(r,"gmailThreadId","threadId") or "");mid=str(nested(r,"gmailMessageId","messageId","id") or "")
   if tid:out[tid]={"threadId":tid,"gmailMessageId":mid,"recipientEmail":email(r.get("recipientEmail")),"companyName":r.get("companyName"),"subject":r.get("subject"),"planItemId":r.get("planItemId") or r.get("draftId")}
 return out
def ingest(ts):
 if not legacy_gmail_read_enabled():
  client=RbwSovereignDataClient(); replies=[]
  tracked=sent_threads()
  try: rows=client.list_email_artifacts(provider_slug="gmail",limit=300)
  except SovereignDataError: rows=[]
  for row in rows:
   tid=str(row.get("parent_external_id") or row.get("parentExternalId") or "")
   if not tid or tid not in tracked: continue
   meta=tracked[tid]
   mid=str(row.get("external_id") or row.get("externalId") or row.get("id") or "")
   if not mid or mid==meta.get("gmailMessageId"): continue
   rmeta_raw=row.get("metadata_json")
   rmeta=dict(rmeta_raw) if isinstance(rmeta_raw,dict) else {}
   sender=email(parseaddr(str(rmeta.get("from") or row.get("owner_actor_email") or ""))[1])
   if not sender or sender==SENDER or sender.endswith("@robinswood.io"): continue
   replies.append({"messageId":mid,"threadId":tid,"fromEmail":sender,"toEmail":email(rmeta.get("to")),"subject":str(row.get("title") or meta.get("subject")),"bodyText":str(row.get("full_text") or row.get("snippet") or ""),"receivedAt":str(row.get("source_updated_at") or ts),"source":"pg19_enterprise_artifacts","campaignId":CAMPAIGN_ID,"companyName":meta.get("companyName"),"planItemId":meta.get("planItemId")})
  return replies
 access=token();replies=[]
 for tid,meta in sent_threads().items():
  r=requests.get(f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{tid}",headers={"Authorization":f"Bearer {access}"},params={"format":"full"},timeout=30)
  if r.status_code==404:continue
  r.raise_for_status()
  for m in r.json().get("messages") or []:
   mid=str(m.get("id") or "")
   if mid==meta.get("gmailMessageId"):continue
   h=headers(m);sender=email(parseaddr(h.get("from") or "")[1])
   if not sender or sender==SENDER or sender.endswith("@robinswood.io"):continue
   replies.append({"messageId":mid,"threadId":tid,"fromEmail":sender,"toEmail":email(h.get("to")),"subject":h.get("subject") or meta.get("subject"),"bodyText":body(m.get("payload") or {}),"receivedAt":datetime.fromtimestamp(int(m.get("internalDate") or 0)/1000,timezone.utc).isoformat().replace("+00:00","Z") if m.get("internalDate") else ts,"source":"gmail_thread_ingest","campaignId":CAMPAIGN_ID,"companyName":meta.get("companyName"),"planItemId":meta.get("planItemId")})
 return replies
def bounce(r,b):
 t=(str(r.get("subject") or "")+"\n"+b).lower();return any(x in email(r.get("fromEmail")) for x in BOUNCE_FROM) or any(x in t for x in BOUNCE_BODY)
def bounced_to(r,b):
 text=b+"\n"+str(r.get("subject") or "")
 for pat in (r"Final-Recipient:\s*rfc822;\s*([^\s;<>]+@[^\s;<>]+)",r"RCPT TO:<([^>]+@[^>]+)>",r"following address\(es\) failed:\s*([^\s;<>]+@[^\s;<>]+)"):
  m=re.search(pat,text,re.I)
  if m:return email(m.group(1).strip(".,;"))
 return email(r.get("recipientEmail") or r.get("toEmail"))
def classify(r,b):
 if is_delivery_challenge(r.get("fromEmail"),r.get("subject"),b):return "delivery_challenge"
 if bounce(r,b):return "hard_bounce_auto_suppression"
 t=b.lower()
 if any(x in t for x in NEG):return "unsubscribe_or_negative"
 if any(x in t for x in POS):return "positive_interest_human_required"
 return "ambiguous_reply_human_required" if t.strip() else "empty"
def suppress(addr,reason,source,ts):
 obj=read(SUPPRESSION,{});obj=obj if isinstance(obj,dict) else {};obj.setdefault("records",[])
 for r in (obj.get("blockedRecipients") or [])+(obj.get("records") or []):
  if email((r or {}).get("email") or (r or {}).get("value"))==addr:return {"email":addr,"status":"already_suppressed"}
 row={"email":addr,"status":"do_not_contact","active":True,"reason":reason,"source":source,"createdAt":ts,"campaignId":CAMPAIGN_ID};obj["records"].append(row);write(SUPPRESSION,obj);return {"email":addr,"status":"suppression_applied","record":row}
def main():
 ts=now();
 if not INBOX.exists():write(INBOX,{"generatedAt":ts,"status":"awaiting_replies","replies":[]})
 state=read(STATE,{"processedMessageIds":[]});seen=set(state.get("processedMessageIds") or []);err=None
 try:gmail=ingest(ts)
 except Exception as e:gmail=[];err=f"{type(e).__name__}: {e}"
 combined=gmail+(read(INBOX,{}).get("replies") or []);processed=[];supp=[];actions=[];challenges=[];ids=[]
 for r in combined:
  mid=str(r.get("messageId") or r.get("id") or f"manual:{r.get('fromEmail')}:{r.get('receivedAt')}")
  if mid in seen:continue
  b=str(r.get("bodyText") or "");cls=classify(r,b);rec={**r,"messageId":mid,"classification":cls,"processedAt":ts,"externalSendAllowed":False};processed.append(rec);ids.append(mid);addr=email(r.get("fromEmail"))
  if cls=="delivery_challenge":challenges.append({"challengeId":"hdf-delivery:"+mid,"sourceMessageId":mid,"threadId":r.get("threadId"),"fromEmail":addr,"subject":r.get("subject"),"status":"delivery_challenge_no_business_reply","automaticChallengeResponseAllowed":False,"createdAt":ts})
  elif cls=="hard_bounce_auto_suppression":supp.append(suppress(bounced_to(r,b),"hdf_hard_bounce_delivery_failure",mid,ts))
  elif cls=="unsubscribe_or_negative" and addr:supp.append(suppress(addr,"hdf_reply_unsubscribe_or_negative",mid,ts))
  elif cls in {"positive_interest_human_required","ambiguous_reply_human_required"}:actions.append({"createdAt":ts,"actionId":"hdf-reply:"+mid,"type":"human_reply_required","classification":cls,"fromEmail":addr,"companyName":r.get("companyName"),"subject":r.get("subject"),"bodyText":b,"sourceMessageId":mid,"threadId":r.get("threadId"),"priority":"high" if cls.startswith("positive") else "medium","owner":"Thibault","status":"pending_human_response"})
 state.update({"processedMessageIds":sorted(seen.union(ids)),"lastRunAt":ts,"lastGmailError":err});write(STATE,state);old=read(HUMAN,{}).get("actions") or [];oldids={x.get("actionId") for x in old if isinstance(x,dict)};merged=old+[x for x in actions if x["actionId"] not in oldids];write(HUMAN,{"generatedAt":ts,"status":"human_in_loop_after_reply","externalSendAllowed":False,"actions":merged});oldc=read(CHALLENGES,{}).get("challenges") or [];oldcids={x.get("challengeId") for x in oldc if isinstance(x,dict)};mergedc=oldc+[x for x in challenges if x["challengeId"] not in oldcids];write(CHALLENGES,{"generatedAt":ts,"status":"delivery_challenges_separated_from_business_replies","automaticResponseAllowed":False,"challenges":mergedc});write(PROPOSALS,{"generatedAt":ts,"status":"suppression_applied_or_proposed","applied":supp,"proposals":[]})
 counts={"gmailThreadsTracked":len(sent_threads()),"gmailRepliesFetched":len(gmail),"newMessagesProcessed":len(processed),"deliveryChallenges":sum(x["classification"]=="delivery_challenge" for x in processed),"businessReplies":sum(x["classification"] in {"unsubscribe_or_negative","positive_interest_human_required","ambiguous_reply_human_required"} for x in processed),"qualifiedPositiveReplies":sum(x["classification"]=="positive_interest_human_required" for x in processed),"hardBounces":sum(x["classification"]=="hard_bounce_auto_suppression" for x in processed),"suppressionApplied":sum(x.get("status")=="suppression_applied" for x in supp),"humanActionsNew":len(actions)};report={"generatedAt":ts,"capabilityId":"robinswood-pme-hdf-reply-unsubscribe-loop","contractVersion":"hdf-reply-loop-v5-delivery-challenge-separated","guardContractVersion":CONTRACT_VERSION,"status":"processed","ok":err is None,"gmailError":err,"externalSendAllowed":False,"counts":counts,"processed":processed,"humanActionsNew":actions,"deliveryChallengesNew":challenges,"suppressionResults":supp,"artifacts":{"json":str(OUT),"deliveryChallengeQueue":str(CHALLENGES),"state":str(STATE),"humanReplyActionQueue":str(HUMAN),"suppressionList":str(SUPPRESSION)}};write(OUT,report);OUT_MD.write_text(f"# PME HDF — reply loop\n\n- Messages: {counts['newMessagesProcessed']}\n- Business replies: {counts['businessReplies']}\n- Delivery challenges: {counts['deliveryChallenges']}\n- Hard bounces: {counts['hardBounces']}\n- Automatic challenge response: **false**\n",encoding="utf-8");LEDGER.parent.mkdir(parents=True,exist_ok=True);f=LEDGER.open("a",encoding="utf-8");f.write(json.dumps({"generatedAt":ts,"counts":counts,"status":report["status"],"gmailError":err},ensure_ascii=False)+"\n");f.close();print(json.dumps({"ok":report["ok"],"status":report["status"],"counts":counts,"gmailError":err,"artifacts":report["artifacts"]},ensure_ascii=False));return 0 if err is None else 1
if __name__=="__main__":raise SystemExit(main())
