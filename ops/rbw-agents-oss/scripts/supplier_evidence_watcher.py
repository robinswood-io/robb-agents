#!/usr/bin/env python3
from __future__ import annotations
import argparse, base64, json
import os
from datetime import datetime, timezone
from pathlib import Path
import requests

from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError

def legacy_gmail_read_enabled() -> bool:
 return os.environ.get('RBW_ALLOW_LEGACY_GMAIL_READ', '0').strip().lower() in {'1', 'true', 'yes'}

WS=Path('/home/craft/.craft-agent/workspaces/my-workspace-2'); OPS=WS/'campaigns/ops'
CREDS=Path('/home/craft/.craft-agent/xdg-config/google-mcp/credentials.json'); TOKENS=Path('/home/craft/.craft-agent/xdg-data/google-mcp/tokens.json')
CONTRACT=Path('/srv/rbw-agents-oss/config/supplier-evidence-watch-contract.json')
STATE=OPS/'supplier-evidence-watch-state.json'; OUT=OPS/'supplier-evidence-watch-last.json'; OUT_MD=OPS/'supplier-evidence-watch-last.md'; HISTORY=OPS/'supplier-evidence-watch-history.jsonl'

def now(): return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def load(p:Path,d:Any):
 try: return json.loads(p.read_text(encoding='utf-8'))
 except FileNotFoundError: return d
 except Exception as e: raise ValueError(f'{p.name}: invalid_json:{type(e).__name__}')
def write(p:Path,d:Any): p.parent.mkdir(parents=True,exist_ok=True); p.write_text(json.dumps(d,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def access():
 c=load(CREDS,{}).get('installed',{}); t=load(TOKENS,{})
 r=requests.post(c['token_uri'],data={'client_id':c['client_id'],'client_secret':c['client_secret'],'refresh_token':t['refresh_token'],'grant_type':'refresh_token'},timeout=30); r.raise_for_status(); return r.json()['access_token']
def api(a:str,path:str,params:dict[str,Any]):
 r=requests.get('https://gmail.googleapis.com/gmail/v1/users/me/'+path,headers={'Authorization':'Bearer '+a},params=params,timeout=30); r.raise_for_status(); return r.json()
def hdr(m:dict[str,Any],n:str)->str:
 for h in (m.get('payload') or {}).get('headers',[]):
  if str(h.get('name','')).lower()==n.lower(): return str(h.get('value') or '')
 return ''
def attachments(p:dict[str,Any])->bool:
 if p.get('filename') and (p.get('body') or {}).get('attachmentId'): return True
 return any(attachments(x) for x in (p.get('parts') or []))
def classify(subject:str,snippet:str,has_attachment:bool)->str:
 text=(subject+'\n'+snippet).lower()
 strong=['dpa','data processing','accord de traitement','sous-traitant','subprocessor','certificat','certification','iso 27001','iso/iec 27001','audit','annexe','avenant']
 public=['page publique','informations légales','informations legales','conditions générales','conditions generales','confidentialité','privacy','sécurité','securite']
 if any(x in text for x in strong): return 'candidate_substantive_evidence_requires_human_review'
 if any(x in text for x in public): return 'public_reference_or_acknowledgement_not_account_evidence'
 return 'supplier_reply_requires_human_review'
def render(r):
 lines=['# Supplier Evidence Watch','','- Generated: '+r['generatedAt'],'- Status: **'+r['status']+'**','- Scope: read-only Gmail metadata/snippet scan; no outbound send, archive or compliance decision.','','## Counts']
 for k,v in r['counts'].items(): lines.append(f'- {k}: {v}')
 lines+=['','## New items']
 for x in r['newItems']: lines.append(f"- {x['supplier']} — {x['classification']} — {x['subject'][:160]}")
 if not r['newItems']: lines.append('- None')
 return '\n'.join(lines)+'\n'
def run():
 c=load(CONTRACT,{}); assert c.get('schemaVersion')=='supplier-evidence-watch-contract-v1','unsupported_contract'
 seen=set(str(x) for x in load(STATE,{}).get('seenMessageIds',[])); allrows=[]
 if legacy_gmail_read_enabled():
  a=access()
  for supplier,spec in c['suppliers'].items():
   q=str(spec['gmailQuery']); refs=api(a,'messages',{'q':q,'maxResults':int(c.get('maxResultsPerSupplier',50))}).get('messages',[])
   for ref in refs:
    mid=str(ref.get('id',''))
    if not mid: continue
    msg=api(a,'messages/'+mid,{'format':'full','metadataHeaders':['Subject','From','Date']})
    row={'messageId':mid,'threadId':str(msg.get('threadId','')),'supplier':supplier,'from':hdr(msg,'From'),'subject':hdr(msg,'Subject'),'date':hdr(msg,'Date'),'hasAttachment':attachments(msg.get('payload') or {}),'classification':classify(hdr(msg,'Subject'),str(msg.get('snippet') or ''),attachments(msg.get('payload') or {}))}
    allrows.append(row)
 else:
  client=RbwSovereignDataClient()
  try:
   email_rows=client.list_email_artifacts(provider_slug='gmail',limit=200)
  except SovereignDataError:
   email_rows=[]
  for supplier,spec in c['suppliers'].items():
   q_tokens=[t.lower() for t in str(spec.get('gmailQuery') or '').replace('"',' ').split() if t and ':' not in t]
   for er in email_rows:
    mid=str(er.get('external_id') or er.get('externalId') or er.get('id') or '')
    if not mid: continue
    meta_raw=er.get('metadata_json')
    meta:dict[str,object]=dict(meta_raw) if isinstance(meta_raw,dict) else {}
    subj=str(er.get('title') or '')
    snip=str(er.get('snippet') or '')
    frm=str(meta.get('from') or er.get('owner_actor_email') or '')
    hay=(subj+' '+snip+' '+frm+' '+supplier).lower()
    if q_tokens and not any(tok in hay for tok in q_tokens): continue
    has_att=bool(meta.get('hasAttachments') or meta.get('attachments'))
    allrows.append({'messageId':mid,'threadId':str(er.get('parent_external_id') or er.get('parentExternalId') or mid),'supplier':supplier,'from':frm,'subject':subj,'date':str(er.get('source_updated_at') or ''),'hasAttachment':has_att,'classification':classify(subj,snip,has_att)})
 byid={x['messageId']:x for x in allrows}; new=[x for x in byid.values() if x['messageId'] not in seen]
 seen.update(byid); state={'schemaVersion':'supplier-evidence-watch-state-v1','updatedAt':now(),'seenMessageIds':sorted(seen)[-2000:]}; write(STATE,state)
 counts={'messagesObserved':len(byid),'newItems':len(new),'candidateSubstantiveEvidence':sum(x['classification'].startswith('candidate_') for x in new),'publicReferences':sum(x['classification'].startswith('public_') for x in new),'otherRepliesForReview':sum(x['classification'].startswith('supplier_') for x in new)}
 r={'generatedAt':now(),'contractVersion':c['schemaVersion'],'capabilityId':'supplier-evidence-watch','ok':True,'status':'processed_review_only','counts':counts,'newItems':new,'sideEffects':{'externalSends':0,'crmMutations':0,'accountingMutations':0,'autoArchive':False,'autoComplianceDecision':False},'artifacts':{'state':str(STATE),'reportJson':str(OUT),'reportMd':str(OUT_MD)},'updatedBy':'supplier-evidence-watch'}
 write(OUT,r); OUT_MD.write_text(render(r),encoding='utf-8');
 with HISTORY.open('a',encoding='utf-8') as f:f.write(json.dumps(r,ensure_ascii=False)+'\n')
 return r
def selftest():
 assert classify('DPA signé','',False).startswith('candidate_'); assert classify('Lien vers nos informations légales','',False).startswith('public_'); assert classify('Bonjour','',False).startswith('supplier_')
 return {'ok':True,'status':'passed','tests':['dpa_candidate_needs_review','public_reference_not_compliance','unknown_reply_needs_review'],'sideEffects':{'externalSends':0,'autoArchive':False}}
def main():
 p=argparse.ArgumentParser();p.add_argument('--self-test',action='store_true');args=p.parse_args();r=selftest() if args.self_test else run();print(json.dumps({'ok':r['ok'],'status':r['status'],'counts':r.get('counts'),'sideEffects':r.get('sideEffects'),'artifacts':r.get('artifacts')},ensure_ascii=False))
if __name__=='__main__': main()
