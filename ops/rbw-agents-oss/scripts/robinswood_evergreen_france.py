#!/usr/bin/env python3
"""Evergreen French press / SME / mid-market campaigns with evidence-based learning."""
from __future__ import annotations
import argparse, base64, fcntl, hashlib, html, ipaddress, json, re, socket, unicodedata
from datetime import datetime, timedelta, timezone
from email import policy as email_policy
from email.parser import BytesParser
from pathlib import Path
from urllib import request, parse
from zoneinfo import ZoneInfo
import scotland_executive_conference_october as transport
import evergreen_sender_pilot as sender_pilot
from email.message import EmailMessage
import evergreen_queue_continuity as continuity
from lib.rbw_campaign_pg_adapter import CampaignStateStore, default_sovereign_client, email_sha256, find_gmail_artifact_by_id, open_campaign_store, search_gmail_artifacts
from lib.rbw_pg_state_store import allow_legacy_gmail_read, legacy_sqlite_read_import_enabled, load_legacy_sqlite_rows_readonly

WS=Path('/home/craft/.craft-agent/workspaces/my-workspace-2')
OPS=WS/'campaigns/ops'
ROOT=OPS/'product-campaigns/robinswood-evergreen-france'
POLICY=Path('/srv/rbw-agents-oss/config/robinswood-evergreen-france.json')
LANES=('presse','pme','eti')
IDS={x:'robinswood-evergreen-france-'+x for x in LANES}
ROLE=re.compile(r'présiden|presiden|directeur|directrice|gérant|gerant|chief|ceo|rédact|redact|journalist',re.I)
EMAIL=re.compile(r'[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}',re.I)
EDITORIAL=re.compile(r'^(redaction|rédaction|editorial|editor|newsroom|presse|press|tips|tribune|podcast)@',re.I)
EMPLOYEES={'21':50,'22':100,'31':200,'32':250,'41':500,'42':1000,'51':2000}
def now():return datetime.now(timezone.utc)
def stamp(t):return t.isoformat().replace('+00:00','Z')
def dt(s):return datetime.fromisoformat(s.replace('Z','+00:00'))
def norm(s):return ''.join(c for c in unicodedata.normalize('NFKD',str(s or '').lower()) if not unicodedata.combining(c))
def read(p,default=None):
 try:return json.loads(Path(p).read_text())
 except FileNotFoundError:return {} if default is None else default
def save(p,obj):transport.save(p,obj)
def digest(obj):return transport.digest(obj)
def contract(path=POLICY):
 c=read(path);assert c.get('authorization',{}).get('source')=='human_evergreen_campaign_request_2026-10-02','missing_human_authorization'
 assert c['authorization']['scopeSha256']==digest({k:v for k,v in c.items() if k!='authorization'}),'contract_scope_changed'
 assert c['sender']=='thibault@robinswood.io' and c['timezone']=='Europe/Paris'
 assert c['paidAllowed'] is False and c['crmWriteAllowed'] is False and c['linkedinWriteAllowed'] is False
 assert c['lanes']=={'presse':{'dailyMax':5,'weeklyMax':20},'pme':{'dailyMax':3,'weeklyMax':10},'eti':{'dailyMax':2,'weeklyMax':10}}
 assert c['canaryDailyMax']==1 and c['maxTouchesWithoutReply']==2
 assert c['windows']==[['09:00','12:00'],['14:00','18:00']] and c['minimumIntervalSeconds']==600
 assert c['proofMaxAgeDays']==7 and c['copyVersion']=='2026-10-02.2'
 assert c['autoRecovery']=={'cooldownDays':7,'minimumFreshSmtpContacts':3,'complaintRecoveryAllowed':False,'capAfterRecovery':1}
 r=c.get('postScotlandRamp')
 if r:
  assert r['authorizationSource']=='human_post_scotland_daily_ramp_request_2026-10-04' and r['approvedBy']=='Thibault'
  assert r['scope']=='combined_french_portfolio_including_replies_and_followups'
  assert r['predecessorCampaignId']=='scotland-executive-conference-october-2026'
  assert (r['dailyMax'],r['weeklyMax'],r['steadyDailyMax'],r['steadyWeeklyMax'])==(20,100,30,150)
  assert r['laneDailyMax']=={'presse':4,'pme':10,'eti':6}
  change=r.get('allocationChange')
  expected={'presse':6,'pme':15,'eti':9}
  if change:
   assert change['source']=='human_post_scotland_daily30_press10_request_2026-10-04' and change['approvedBy']=='Thibault'
   assert change['scope']=='target_30_total_press_10_prospecting_20'
   assert change['previousSteadyLaneDailyMax']==expected
   previous={k:v for k,v in c.items() if k not in ['authorization','senderPilot']}
   previous['postScotlandRamp']={k:v for k,v in r.items() if k!='allocationChange'}|{'steadyLaneDailyMax':expected}
   assert digest(previous)==change['previousScopeSha256'],'allocation_prior_scope_changed'
   expected={'presse':10,'pme':12,'eti':8}
  assert r['steadyLaneDailyMax']==expected
  assert (r['healthyCompletedBusinessDays'],r['minimumVerifiedEffectsPerHealthyDay'])==(5,10)
  assert all(r[k] is True for k in ['requireCurrentPredecessorContractExpiry','requireNoUnknownEffects','preserveRecoveryCanary'])
 sender_pilot.verify_contract(c,digest)
 return c
def in_window(t,c):
 x=t.astimezone(ZoneInfo(c['timezone']));h=x.strftime('%H:%M')
 return x.weekday()<5 and any(a<=h<b for a,b in c['windows'])
def db_open(root, *, store=None):
 root.mkdir(parents=True,exist_ok=True)
 db=open_campaign_store(campaign='robinswood-evergreen-france',namespace='evergreen',store=store)
 sender_pilot.ensure_schema(db,root);continuity.ensure_schema(db,root)
 return db
def import_legacy_sqlite_readonly(db: CampaignStateStore, sqlite_path: Path) -> dict[str, int]:
 if not legacy_sqlite_read_import_enabled():return {}
 mapping=[('candidates','candidate',lambda r:email_sha256(str(r['email']))),('touches','touch',lambda r:str(r['operation'])),('replies','reply',lambda r:str(r['message_id'])),('legacy','legacy',lambda r:email_sha256(str(r['email']))),('research','research',lambda r:str(r['siren'])),('metadata','metadata',lambda r:str(r['key'])),('sender_bindings','sender_binding',lambda r:str(r['account'])),('historical_threads','historical_thread',lambda r:email_sha256(str(r['email'])))]
 counts={}
 for tbl,kind,key_fn in mapping:
  try:rows=load_legacy_sqlite_rows_readonly(sqlite_path,f'SELECT * FROM {tbl}')
  except Exception:rows=[]
  for r in rows:db.put_item(kind,key_fn(r),r,state=str(r.get('state') or r.get('status') or r.get('reason') or r.get('kind') or 'active'),recipient_email=str(r['email']) if r.get('email') else None)
  counts[tbl]=len(rows)
 return counts
def suppressed(root=OPS.parent):
 obj=read(root/'contact-suppression.json');out=set()
 for k in ['records','blockedRecipients','items']:
  for r in obj.get(k,[]):
   if isinstance(r,dict) and r.get('active') is not False and (r.get('active') is True or r.get('status') in ['do_not_contact','blocked','unsubscribe','opt_out','bounced_invalid_email'] or str(r.get('status','')).startswith('cooldown_')):
    out.add(str(r.get('email') or r.get('value','')).lower())
 return out
def suppress(email,kind,message_id,path=OPS.parent/'contact-suppression.json'):
 with path.with_suffix('.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX);obj=read(path)
  if email not in suppressed(path.parent):
   obj.setdefault('records',[]).append({'email':email,'active':True,'status':'do_not_contact','reason':kind,'sourceGmailMessageId':message_id,'createdAt':stamp(now()),'campaignId':'robinswood-evergreen-france'})
   obj['updatedAt']=stamp(now());save(path,obj)
def append_legacy(db: CampaignStateStore, row):
 email=str(row.get('email') or row.get('recipientEmail','')).lower()
 if email:
  db.put_item_if_absent('legacy',email_sha256(email),{'email':email,'campaign':row.get('campaignId','legacy'),'message_id':row.get('gmailMessageId') or row.get('gmail_id'),'subject':row.get('subject'),'state':row.get('status') or row.get('event','prior_contact')},state=str(row.get('status') or row.get('event','prior_contact')),recipient_email=email)
def import_reserves(db,ops=OPS,cfg=Path('/srv/rbw-agents-oss/config')):
 # Historical contacts and operator holds never become a new cold contact.
 for name in ['robinswood-media-authority-2026-ledger.jsonl','robinswood-pme-hdf-audited-mailer-ledger.jsonl','robinswood-pme-hdf-audited-dispatch-ledger.jsonl','robinswood-flow-email-ledger.jsonl']:
  p=ops/name
  if p.exists():
   for line in p.read_text().splitlines():
    r=json.loads(line)
    if r.get('status') in ['sent','sent_verified','sent_needs_manual_verification','already_sent_after_verified_lookup'] or r.get('event')=='sent':append_legacy(db,r)
 for r in read(ops.parent/'press-campaign-database.json').get('contacts',[]):append_legacy(db,{**r,'status':'operator_legacy_hold'})
 # The old canary lane stays paused; its reserve is requalified from primary sources.
 seeds=read(ops/'robinswood-pme-hdf-full-seed-2026-06-18.json').get('items',[])
 by_name={norm(x.get('companyName')):x for x in seeds}
 for x in read(ops/'robinswood-pme-hdf-email-drafts-prepare-only-latest.json').get('drafts',[]):
  email=str(x.get('recipientEmail','')).lower();seed=by_name.get(norm(x.get('companyName')),{})
  if not EMAIL.fullmatch(email):continue
  c={'email':email,'name':x.get('recipientName',''),'company':x.get('companyName',''),'siren':seed.get('siren'),'domain':email.split('@')[1],
     'sourceUrls':['https://'+email.split('@')[1]+'/','https://'+email.split('@')[1]+'/mentions-legales/','https://'+email.split('@')[1]+'/contact/'],
     'topic':x.get('profileControl',{}).get('contextStrength',{}).get('synthesizedAngle','')}
  lower=EMPLOYEES.get(str(seed.get('tranche_effectif_salarie')),0)
  c['lane']='eti' if str(seed.get('employeeRange','')).startswith(('250','500','1000','2000')) or lower>=250 else 'pme'
  put_candidate(db,c)
 seeds=read(cfg/'oss-media-authority-seeds.json')
 seeds=seeds if isinstance(seeds,list) else seeds.get('items',seeds.get('seeds',[]))
 for x in seeds:
  if not isinstance(x,dict) or x.get('language') not in (None,'fr','fr-FR'):continue
  email=str(x.get('email','')).lower();url=x.get('sourceUrl','')
  if not EMAIL.fullmatch(email) or not url:continue
  domain=email.split('@')[1];primary=url if url.startswith('https://') and (parse.urlparse(url).hostname or '').removeprefix('www.')==domain.removeprefix('www.') else 'https://'+domain+'/'
  put_candidate(db,{'email':email,'name':x.get('contactName',''),'company':x.get('media',''),'lane':'presse','domain':domain,
   'sourceUrls':[primary],'discoverySource':url,'topic':x.get('angle',''),'fitScore':x.get('fitScore',0),'segment':x.get('segment','')})
 for c in read(cfg/'robinswood-evergreen-france-primary-seeds.json').get('contacts',[]):
  if c.get('lane')=='presse' and EMAIL.fullmatch(c.get('email','')) and c.get('domain') and c.get('sourceUrls') and all(owned_domain(u,c['domain']) for u in c['sourceUrls']):put_candidate(db,c)
 for x in read(ops/'robinswood-media-contact-base-2026-enriched.json').get('contacts',[]):
  email=str(x.get('email') or x.get('enrichedEmail') or '').lower()
  if x.get('country')!='FR' or x.get('countryConfidence')=='medium_francophone' or not EMAIL.fullmatch(email):continue
  if x.get('legacyPrStatus') or x.get('suppressionStatus') or str(x.get('outreachStatus','')).startswith('not_eligible'):continue
  domain=email.split('@')[1];url=x.get('sourceUrl') or ''
  put_candidate(db,{'email':email,'name':x.get('contactName',''),'company':x.get('media',''),'lane':'presse','domain':domain,
   'sourceUrls':[url if url.startswith('https://') and (parse.urlparse(url).hostname or '').removeprefix('www.')==domain.removeprefix('www.') else 'https://'+domain+'/'],'discoverySource':url,
   'topic':'IA et décisions des dirigeants PME/ETI','fitScore':x.get('qualityScore',0),'segment':'journalist','emailVerification':x.get('emailVerification',{})})
def put_candidate(db: CampaignStateStore, c):
 if c['lane'] not in LANES:return
 account=c.get('siren') or c.get('company','').lower() or c['domain']
 existing=db.get_item('candidate',email_sha256(c['email']))
 if existing:
  old=json.loads(str(existing['payload']))
  if old.get('name')!=c.get('name') or old.get('company')!=c.get('company'):return
  repaired=bool(old.get('sourceUrls') and not old['sourceUrls'][0].startswith('https://') and c.get('sourceUrls') and c['sourceUrls'][0].startswith('https://'))
  verification=c.get('emailVerification')
  if repaired or (verification and verification!=old.get('emailVerification')):
   if repaired:old['sourceUrls']=c['sourceUrls'];old['discoverySource']=c.get('discoverySource')
   if verification:old['emailVerification']=verification
   db.put_item('candidate',email_sha256(c['email']),{**existing,'payload':json.dumps(old,ensure_ascii=False),'checked':None,'proof':None,'reason':'primary_source_or_delivery_evidence_refreshed'},state='primary_source_or_delivery_evidence_refreshed',campaign=IDS[c['lane']],recipient_email=c['email'])
 else:
  db.put_item('candidate',email_sha256(c['email']),{'email':c['email'],'lane':c['lane'],'account':account,'payload':json.dumps(c,ensure_ascii=False),'proof':None,'checked':None,'reason':'needs_primary_requalification'},state='needs_primary_requalification',campaign=IDS[c['lane']],recipient_email=c['email'])
def safe_url(url):
 u=parse.urlparse(url)
 if u.scheme!='https' or u.username or u.password or u.port not in (None,443):raise ValueError('unsafe_source_url')
 for x in socket.getaddrinfo(u.hostname,443):
  if not ipaddress.ip_address(x[4][0]).is_global:raise ValueError('private_source_address')
 return u
class SafeRedirect(request.HTTPRedirectHandler):
 def redirect_request(self,req,fp,code,msg,headers,newurl):
  safe_url(newurl);return super().redirect_request(req,fp,code,msg,headers,newurl)
def fetch(url):
 safe_url(url)
 req=request.Request(url,headers={'User-Agent':'Robinswood-Evidence-Research/1.0 (+https://robinswood.io/)'})
 with request.build_opener(SafeRedirect()).open(req,timeout=8) as r:
  safe_url(r.url);data=r.read(700001)
  if len(data)>700000:raise ValueError('source_too_large')
  return data.decode('utf-8',errors='replace'),r.url
def published_emails(data):
 emails={x.lower() for x in EMAIL.findall(html.unescape(data))}
 # Decode only mailbox literals published in the site's public HTML template.
 for token in re.findall(r'data-cfemail=[\"\x27]([0-9a-fA-F]+)',data):
  if len(token)>512:continue
  try:
   value=bytes.fromhex(token);email=bytes(x^value[0] for x in value[1:]).decode('utf-8')
   if EMAIL.fullmatch(email):emails.add(email.lower())
  except (ValueError,IndexError,UnicodeDecodeError):pass
 return emails
def public_page(url):
 data,final=fetch(url);text=html.unescape(re.sub('<[^>]+>',' ',re.sub(r'<(script|style)\b[^>]*>.*?</\1>',' ',data,flags=re.S|re.I)))
 text=re.sub(r'\s+',' ',text).strip()
 links=[]
 for link in re.findall(r'href=["\x27]([^"\x27]+)',html.unescape(data)):
  target=parse.urljoin(final,link)
  target=parse.urldefrag(target)[0];path=parse.urlparse(target).path
  relevant=re.search(r'contact|redaction|rédaction|mentions|presse|gouvernance|direction|societe|a-propos|about|company|(?:^|[-/])equipes?(?:[-/]|$)',path,re.I)
  asset=re.search(r'\.(css|js|json|png|jpg|jpeg|svg|woff2?|pdf)$',path,re.I)
  if parse.urlparse(target).hostname==parse.urlparse(final).hostname and relevant and not asset and target not in links:links.append(target)
 blocks=[]
 for tag,body in re.findall(r'<(p|li|h[1-6]|td|div)\b[^>]*>(.*?)</\1>',data,re.I|re.S):
  block=re.sub(r'\s+',' ',html.unescape(re.sub('<[^>]+>',' ',body))).strip()
  if 0<len(block)<=260:blocks.append(block)
 return {'url':final,'sha256':hashlib.sha256(data.encode()).hexdigest(),'text':text,'emails':published_emails(data),'contactLinks':links[:3],'roleBlocks':blocks,'language':next(iter(re.findall(r'<html[^>]*lang=[\"\x27]([^\"\x27]+)',data,re.I)), '')}
def cached_delivery(email,t,ops=OPS):
 obj=read(ops/'contact-quality-verification-cache.json')
 v=obj.get('items',{}).get(hashlib.sha256(email.encode()).hexdigest(),{})
 q=v.get('verification',{})
 return bool(v.get('updatedAt') and 0<=(t-dt(v['updatedAt'])).total_seconds()<7*86400 and q.get('result') in ['deliverable','valid'] and q.get('smtp_check') is True and q.get('accept_all') is False and q.get('block') is False)
def provider_delivery(c,t):
 v=c.get('emailVerification',{});checked=v.get('checkedAt')
 return bool(checked and 0<=(t-dt(checked)).total_seconds()<7*86400 and v.get('provider')=='hunter' and v.get('statusCode')==200 and v.get('result') in ['deliverable','valid'] and int(v.get('score') or 0)>=95 and v.get('smtpCheck') is True and v.get('acceptAll') is False and v.get('block') is False)
def delivery_blocker(c,t,ops=OPS):
 obj=read(ops/'contact-quality-verification-cache.json')
 cached=obj.get('items',{}).get(hashlib.sha256(c['email'].encode()).hexdigest(),{})
 evidence=[(cached.get('updatedAt'),cached.get('verification',{})),(c.get('emailVerification',{}).get('checkedAt'),c.get('emailVerification',{}))]
 for checked,v in evidence:
  if checked and 0<=(t-dt(checked)).total_seconds()<30*86400 and (v.get('result') in ['risky','undeliverable'] or (v.get('accept_all') is True or v.get('acceptAll') is True)):
   return 'recent_adverse_delivery_evidence'
 return None
def owned_domain(url,domain):
 host=(parse.urlparse(url).hostname or '').lower().removeprefix('www.')
 domain=domain.lower().removeprefix('www.')
 return host==domain or host.endswith('.'+domain)
def primary_mandate(pages,name):
 tokens=norm(name).split()
 if len(tokens)<2:return None
 fullname=r'\s+'.join(re.escape(x) for x in tokens)
 role=r'(?:president(?:e)?|direct(?:eur|rice)(?:\s+general[e]?)?|ceo|chief executive officer|gerant(?:e)?)'
 pattern=re.compile(r'(?:'+fullname+r'\W{0,12}(?:notre\s+|est\s+|le\s+|la\s+)?(?P<after>'+role+r')|(?P<before>'+role+r')\W{0,12}'+fullname+r')')
 for p in pages:
  path=norm(parse.urlparse(p['url']).path)
  if not re.search(r'societe|a-propos|about|company|groupe|equipe|team|gouvernance|direction|mentions',path) or re.search(r'actualit|news|blog|article|archive|histoire',path):continue
  for block in p.get('roleBlocks',[]):
   text=norm(block)
   if re.search(r'\bancien|\bancienne|\bex-|jusqu|etait|historique',text):continue
   match=pattern.search(text)
   if match:return {'qualite':match['after'] or match['before'],'sourceUrl':p['url'],'sourceSha256':p['sha256'],'basis':'primary_company_professional_mandate'}
 return None
def primary_sirens(pages):
 values=[]
 for page in pages:
  for m in re.finditer(r'\b(?:SIREN|SIRET|RCS)\b',page['text'],re.I):
   tail=page['text'][m.end():m.end()+80]
   number=re.search(r'(?<!\d)(\d(?:[\s.]*\d){13}|\d(?:[\s.]*\d){8})(?!\d)',tail)
   if number:
    digits=re.sub(r'\D','',number[1]);siren=digits[:9]
    if siren not in values:values.append(siren)
 return values[:3]
def refresh_proof(c,t,fetch_page=public_page,get_json=None,ops=OPS):
 if c['lane']!='presse' and transport.GENERIC.match(c['email']):return {'ok':False,'reason':'generic_mailbox_does_not_bind_executive','checkedAt':stamp(t)}
 bad=delivery_blocker(c,t,ops)
 if bad:return {'ok':False,'reason':bad,'checkedAt':stamp(t)}
 pages=[]
 for u in c['sourceUrls'][:3]:
  if not owned_domain(u,c['domain']):continue
  try:
   page=fetch_page(u)
   if owned_domain(page['url'],c['domain']):pages.append(page)
  except Exception:pass
 if pages:
  for u in pages[0].get('contactLinks',[])[:3]:
   if u in {p['url'] for p in pages}:continue
   if not owned_domain(u,c['domain']):continue
   try:
    page=fetch_page(u)
    if owned_domain(page['url'],c['domain']):pages.append(page)
   except Exception:pass
 if not pages:return {'ok':False,'reason':'primary_sources_unavailable','checkedAt':stamp(t)}
 email=c['email'];literal=any(email in {x.lower() for x in p['emails']} and owned_domain(p['url'],c['domain']) for p in pages)
 if literal:
  try:
   mx=json.loads(fetch('https://dns.google/resolve?'+parse.urlencode({'name':c['domain'],'type':'MX'}))[0])
   if not any(a.get('type')==15 and a.get('data','').split()[-1]!='.' for a in mx.get('Answer',[])):literal=False
  except Exception:literal=False
 if not literal and not (cached_delivery(email,t,ops) or provider_delivery(c,t)):return {'ok':False,'reason':'fresh_exact_email_or_valid_non_catchall_proof_missing','checkedAt':stamp(t)}
 text=norm(' '.join(p['text'] for p in pages));proof={'checkedAt':stamp(t),'emailBasis':'primary_public_exact_email' if literal else 'fresh_valid_non_catchall_cache',
 'sources':[{'url':p['url'],'sha256':p['sha256']} for p in pages], 'smtpVerified':cached_delivery(email,t,ops) or provider_delivery(c,t)}
 if c['lane']=='presse':
  editorial=bool(EDITORIAL.match(email)) or bool(c.get('name') and norm(c['name']) in text and ROLE.search(text)) or (c.get('segment')=='podcast' and email.startswith('contact@') and 'podcast' in text)
  fit=c.get('fitScore',0)>=72 and any(w in text for w in ['entrepris','econom','business','dirigeant','pme','eti','industrie','technolog','innovation','intelligence artificielle'])
  french=any(p.get('language','').lower().startswith('fr') for p in pages)
  if not french:french=sum(w in text for w in [' les ',' des ',' pour ',' dans ',' une '])>=4
  proof.update(ok=editorial and fit and french,reason='qualified_editorial_primary_source' if editorial and fit and french else 'editorial_role_language_or_business_beat_unproven')
 else:
  sirens=[c['siren']] if c.get('siren') else primary_sirens(pages)
  if not sirens:return {**proof,'ok':False,'reason':'siren_missing'}
  words=[w for w in norm(c.get('company','')).split() if len(w)>=3 and w not in ['sas','sarl','societe','societes','sa']]
  rows=[];registry_failed=False
  for siren in sirens:
   url='https://recherche-entreprises.api.gouv.fr/search?'+parse.urlencode({'q':siren})
   try:d=get_json(url) if get_json else json.loads(fetch(url)[0])
   except Exception:registry_failed=True;continue
   row=next((x for x in d.get('results',[]) if x.get('siren')==siren),{})
   if row and words and all(w in norm(row.get('nom_complet','')) and w in text for w in words) and siren in primary_sirens(pages):rows.append((row,url))
  if len(rows)!=1:return {**proof,'ok':False,'reason':'registry_unavailable' if not rows and registry_failed else 'primary_company_identity_ambiguous_or_unproven'}
  row,url=rows[0];c['siren']=row['siren']
  lower=EMPLOYEES.get(row.get('tranche_effectif_salarie'),0)
  name=norm(c.get('name','')).split();leaders=row.get('dirigeants',[])
  role=next((x for x in leaders if name and name[-1] in norm(x.get('nom','')).split() and name[0] in norm(x.get('prenoms','')).split() and ROLE.search(x.get('qualite',''))),None)
  if not role:role=primary_mandate(pages,c.get('name',''))
  matched_domain=c['siren'] in primary_sirens(pages)
  category=row.get('categorie_entreprise');lane='eti' if category=='ETI' else 'pme'
  individual=name and name[0] in text and name[-1] in text
  capacity=bool(individual) and row.get('statut_diffusion')=='O' and category in ['PME','ETI'] and lower>=50 and row.get('etat_administratif')=='A' and not row.get('siege',{}).get('code_pays_etranger') and int(row.get('annee_tranche_effectif_salarie') or 0)>=t.year-3
  proof.update(ok=bool(role and matched_domain and capacity),reason='qualified_registry_and_exact_email' if role and matched_domain and capacity else 'company_identity_capacity_or_mandate_unproven',
   registryUrl=url,registrySha256=digest(row),category=category,lane=lane,employeeLowerBound=lower,employeeYear=row.get('annee_tranche_effectif_salarie'),
   verifiedRole=role.get('qualite') if role else None,mandateBasis=role.get('basis','current_registry') if role else None,mandateSource=role.get('sourceUrl',url) if role else None,budgetConfirmed=False)
 return proof
def research(db: CampaignStateStore, t, batch=4, lane=None):
 q=continuity.policy()
 week_cutoff=stamp(t-timedelta(days=7));retry_cutoff=stamp(t-timedelta(hours=q['failedProofRetryHours'] if q else 168))
 legacy_emails={str(x['email']) for x in db.list_items('legacy')}
 eligible_hist={str(x['email']) for x in db.list_items('historical_thread') if x.get('status')=='eligible'}
 rows=[]
 for r in db.list_items('candidate'):
  if lane is not None and r.get('lane')!=lane:continue
  email_val=str(r['email'])
  if email_val in legacy_emails and not (q and email_val in eligible_hist):continue
  checked=r.get('checked')
  proof_ok=False
  if r.get('proof'):
   try:proof_ok=bool(json.loads(str(r['proof'])).get('ok'))
   except Exception:proof_ok=False
  if checked is None or str(checked)<week_cutoff or (bool(q) and not proof_ok and str(checked)<retry_cutoff):rows.append(r)
 rows.sort(key=lambda r:(r.get('checked') is not None,str(r.get('checked') or ''),str(r['email'])))
 counts={}
 for r in rows[:batch]:
  c=json.loads(str(r['payload']));proof=refresh_proof(c,t)
  new_lane=str(proof.get('lane',r['lane']));c['lane']=new_lane
  db.put_item('candidate',email_sha256(str(r['email'])),{'email':r['email'],'lane':new_lane,'account':c.get('siren') or r['account'],'payload':json.dumps(c,ensure_ascii=False),'proof':json.dumps(proof,ensure_ascii=False),'checked':stamp(t),'reason':proof['reason']},state=str(proof['reason']),campaign=IDS[new_lane],recipient_email=str(r['email']))
  counts[proof['reason']]=counts.get(proof['reason'],0)+1
 return counts
def reserve_national(db: CampaignStateStore, t, lane):
 key='registry_page_'+lane;old=db.get_metadata(key);page=int(old) if old else 1
 url='https://recherche-entreprises.api.gouv.fr/search?'+parse.urlencode({'categorie_entreprise':'ETI' if lane=='eti' else 'PME','etat_administratif':'A','statut_diffusion':'O','tranche_effectif_salarie':','.join(EMPLOYEES),'per_page':25,'page':page})
 data=json.loads(fetch(url)[0]);added=0
 for r in data.get('results',[]):
  if not str(r.get('nature_juridique','')).startswith(('5','6')) or r.get('statut_diffusion')!='O' or r.get('categorie_entreprise') not in ['PME','ETI'] or not r.get('dirigeants') or EMPLOYEES.get(r.get('tranche_effectif_salarie'),0)<50:continue
  public={k:r.get(k) for k in ['siren','nom_complet','tranche_effectif_salarie','annee_tranche_effectif_salarie','categorie_entreprise','activite_principale','siege']}
  public['leaders']=[{k:x.get(k) for k in ['nom','prenoms','qualite']} for x in r['dirigeants'] if ROLE.search(x.get('qualite',''))]
  if not public['leaders']:continue
  public['sourceUrl']=url
  if db.put_item_if_absent('research',str(r['siren']),{'siren':r['siren'],'payload':json.dumps(public,ensure_ascii=False),'checked':stamp(t),'reason':'needs_official_domain_and_exact_contact'},state='needs_official_domain_and_exact_contact'):
   added+=1
 db.set_metadata(key,str(page+1 if page<data.get('total_pages',1) else 1));return added
def business_days(a,b):
 d=a.astimezone(ZoneInfo('Europe/Paris')).date();end=b.astimezone(ZoneInfo('Europe/Paris')).date();n=0
 while d<end:
  d+=timedelta(days=1);n+=d.weekday()<5
 return n
def learning(db: CampaignStateStore, lane, t, c, sender=None, strategy=None):
 out={}
 all_touches=db.list_items('touch');all_replies=db.list_items('reply')
 for v in ['A','B']:
  rows=[x for x in all_touches if x.get('lane')==lane and x.get('step')=='initial' and x.get('state')=='verified' and x.get('variant')==v and x.get('copy_version')==c['copyVersion']]
  if sender is not None:
   matched=[]
   for row in rows:
    try:identity=sender_pilot.touch_identity(row)
    except Exception:continue
    if identity==(sender,strategy):matched.append(row)
   rows=matched
  matured={str(r['email']) for r in rows if business_days(dt(str(r['created'])),t)>=5}
  target_kind='editorial_request' if lane=='presse' else 'qualified_need'
  successes={str(r['email']) for r in all_replies if r.get('lane')==lane and r.get('kind')==target_kind}&matured
  out[v]={'matured':len(matured),'qualified':len(successes),'posterior':(1+len(successes))/(2+len(matured))}
 enough=all(x['matured']>=8 for x in out.values()) and sum(x['qualified'] for x in out.values())>=3
 winner=max(out,key=lambda v:out[v]['posterior']) if enough and abs(out['A']['posterior']-out['B']['posterior'])>=.1 else None
 result={'copyVersion':c['copyVersion'],'variants':out,'winner':winner,'explorationFloor':.25,'technicalSendsRewarded':False,'bookingsInferred':False,'sender':sender,'senderStrategyVersion':strategy}
 if c.get('senderPilot') and sender is None:
  result['winner']=None
  result['cohorts']={s:learning(db,lane,t,c,s,sender_pilot.VERSION) for s in [sender_pilot.PRIMARY,sender_pilot.ROBB]}
 return result
def choose_variant(email,learn):
 bucket=int(hashlib.sha256(email.encode()).hexdigest(),16)%4
 return learn['winner'] if learn['winner'] and bucket!=0 else ('A' if bucket%2==0 else 'B')
def draft(c,v,step='initial',subject=None):
 name=c.get('name','').split(' ')[0] if c.get('name') and len(c['name'].split())>=2 else ''
 greeting='Bonjour'+(' '+name.title() if name and c['lane']!='presse' else '')+','
 if c['lane']=='presse':
  title='Angle PME/ETI : décider où l’IA mérite un investissement' if v=='A' else 'IA en entreprise : ce qui permet de passer à un usage maîtrisé'
  main=("Je vous propose un angle concret pour votre rédaction : comment un dirigeant distingue un cas d’usage utile d’une démonstration séduisante, puis décide d’investir ou d’arrêter." if v=='A' else
    "Je vous propose un angle terrain pour votre rédaction : qui possède les données, comment les équipes adoptent l’outil et comment mesurer un flux avant et après sa transformation.")
  text=greeting+'\n\n'+main+'\n\nChez Robinswood, nous travaillons sur les flux métier, les outils IA et l’adoption. Exemple de périmètre réalisé : pour Cerfrance Picardie Nord de Seine, conception, développement et maintenance d’une application de gestion des lettres de mission.\n\nSouhaitez-vous une note d’angle courte avec les questions à poser aux dirigeants ? Aucun placement payant ni exclusivité proposés.'
 else:
  # Imported historical angles may be English or unproven; outgoing copy stays French.
  topic='les validations, les documents et le passage entre équipes'
  title=c['company']+' : quel flux mérite d’être simplifié ?' if v=='A' else c['company']+' : un usage IA que vos équipes maîtrisent'
  main=("Un sujet possible chez "+c['company']+" : "+topic+". Où se situent le temps perdu et les reprises ? C’est une hypothèse à vérifier avec vous, sans supposer un gain déjà obtenu." if v=='A' else
    "Un sujet possible chez "+c['company']+" : "+topic+". Quelle étape améliorer en gardant la maîtrise des données, des décisions et de l’outil ?")
  text=greeting+'\n\n'+main+'\n\nRobinswood accompagne les PME et ETI de l’étude du flux à la mise en œuvre. Notre audit stratégique IA (5 000 € HT, dix jours) établit une situation de départ et permet de décider : arrêt, outil, accompagnement ou combinaison.\n\nQuel flux vous coûte aujourd’hui le plus de temps, et dans quel ordre de grandeur ? Une réponse de deux lignes suffit.'
 if step=='followup':text=greeting+'\n\nJe reviens une seule fois sur ma proposition ci-dessous. '+('Une note d’angle sur les décisions IA des PME/ETI serait-elle utile à votre rédaction ?' if c['lane']=='presse' else 'Le sujet est-il pertinent pour votre entreprise, ou faut-il le laisser de côté ?')
 if step=='reply':
  text=greeting+'\n\nMerci pour votre retour. '+('Voici notre angle : partir d’un flux réel, établir le coût total, puis décider de poursuivre ou d’arrêter. Nous pouvons documenter la méthode et le périmètre de nos missions ; aucun gain chiffré n’est annoncé sans mesure. Pour quel format et quelle échéance préparez-vous ce sujet ?' if c['lane']=='presse' else
    'Notre démarche commence par un flux précis, une situation de départ et un coût total. L’audit stratégique IA est proposé à 5 000 € HT sur dix jours ; sa conclusion peut recommander l’arrêt, un outil ou un accompagnement. Quel flux, quel volume et quelle échéance souhaiteriez-vous examiner ?')
 if c.get('_sender')==sender_pilot.ROBB:
  text=text.replace(greeting+'\n\n',greeting+'\n\n'+sender_pilot.DISCLOSURE+'\n\n',1)
 text+='\n\nVotre adresse professionnelle provient de sources publiques en lien avec votre activité. Source : '+c['sourceUrls'][0]+'\nInformations et droits sur vos données : https://robinswood.io/confidentialite — contact : thibault@robinswood.io. Pour ne plus recevoir de message, répondez simplement « STOP » ; l’opposition est gratuite et prise en compte automatiquement.'
 return {'subject':subject or title,'body':text}

def discover_company(db: CampaignStateStore, t, fetch_page=public_page, lane=None, retry_hours=168):
 cutoff=stamp(t-timedelta(hours=retry_hours));target_cat='PME' if lane=='pme' else 'ETI'
 cands=[]
 for row in db.list_items('research'):
  p=json.loads(str(row['payload']))
  if lane is not None and p.get('categorie_entreprise')!=target_cat:continue
  reason_val=str(row.get('reason',''));checked_val=str(row.get('checked',''))
  if reason_val=='needs_official_domain_and_exact_contact' or (checked_val<cutoff and reason_val in ('official_domain_or_public_executive_email_not_found','public_discovery_unavailable_backoff')):
   cands.append(row)
 cands.sort(key=lambda x:(str(x.get('checked','')),str(x.get('siren',''))))
 r=cands[0] if cands else None
 if not r:return {'checked':0,'addedContacts':0}
 item=json.loads(r['payload']);query=item['nom_complet']+' '+r['siren']+' site officiel'
 added=0;reason='official_domain_or_public_executive_email_not_found'
 try:
  q=continuity.policy()
  if q:
   origin=parse.urlparse(item.get('sourceUrl',''))
   allowed={'categorie_entreprise','etat_administratif','statut_diffusion','tranche_effectif_salarie','per_page','page'}
   if origin.scheme!='https' or origin.hostname!='recherche-entreprises.api.gouv.fr' or origin.path!='/search' or not set(parse.parse_qs(origin.query))<=allowed:raise ValueError('public_registry_origin_unproven')
   # Build search terms only from freshly fetched public registry data.
   public=next(x for x in json.loads(fetch(item['sourceUrl'])[0]).get('results',[]) if x.get('siren')==r['siren'] and x.get('statut_diffusion')=='O')
   query='"'+public['nom_complet']+'" site officiel'
  data,_=fetch('https://www.bing.com/search?'+parse.urlencode({'q':query}))
  urls=[]
  for raw in re.findall(r'href=["\'](https://[^"\']+)',html.unescape(data)):
   initial=parse.urlparse(raw)
   if initial.hostname and initial.hostname.endswith('bing.com') and initial.path.startswith('/ck/a'):
    encoded=parse.parse_qs(initial.query).get('u',[''])[0]
    if encoded.startswith('a1'):
     try:raw=base64.urlsafe_b64decode(encoded[2:]+'='*((-len(encoded[2:]))%4)).decode()
     except Exception:continue
   host=(parse.urlparse(raw).hostname or '').lower()
   if any(host==x or host.endswith('.'+x) for x in ['bing.com','microsoft.com','google.com','linkedin.com','facebook.com','pappers.fr','societe.com','annuaire-entreprises.data.gouv.fr','verif.com','pagesjaunes.fr']):continue
   origin='https://'+host+'/'
   if origin not in urls:urls.append(origin)
  for origin in urls[:5]:
   pages=[]
   for suffix in ['', 'mentions-legales/', 'contact/']:
    try:pages.append(fetch_page(origin+suffix))
    except Exception:pass
   text=norm(' '.join(p['text'] for p in pages))
   # A search engine only discovers a URL. The official SIREN proves identity.
   if r['siren'] not in primary_sirens(pages):continue
   domain=(parse.urlparse(origin).hostname or '').removeprefix('www.')
   for link in list(dict.fromkeys(x for page in pages for x in page.get('contactLinks',[])))[:3]:
    if len(pages)>=6:break
    try:pages.append(fetch_page(link))
    except Exception:pass
   for leader in item['leaders']:
    last=norm(leader.get('nom','')).replace(' ','');first=norm(leader.get('prenoms','')).split()
    if not last or not first:continue
    for email in {x.lower() for p in pages for x in p['emails']}:
     local,host=email.split('@')
     if host.removeprefix('www.')!=domain or last not in norm(local).replace('.','').replace('-',''):continue
     # The address must be public; this never constructs or guesses an address.
     c={'email':email,'name':leader['prenoms']+' '+leader['nom'],'company':item['nom_complet'],'siren':r['siren'],'domain':domain,
      'lane':'eti' if item['categorie_entreprise']=='ETI' else 'pme','sourceUrls':[p['url'] for p in pages],
      'topic':'les validations, les documents et le passage entre équipes'}
     had=db.get_item('candidate',email_sha256(email)) is not None
     put_candidate(db,c)
     if not had and db.get_item('candidate',email_sha256(email)) is not None:added+=1
   if added:reason='public_exact_contacts_discovered';break
 except Exception:reason='public_discovery_unavailable_backoff'
 db.put_item('research',str(r['siren']),{**r,'checked':stamp(t),'reason':reason},state=reason)
 return {'checked':1,'addedContacts':added,'reason':reason}

class Gateway(transport.Gateway):
 def prepare(self,item,draft,operation,parent=None):
  sender=item.get('_sender',transport.SENDER);version=item.get('_sender_strategy_version','legacy')
  if sender not in [sender_pilot.PRIMARY,sender_pilot.ROBB]:raise RuntimeError('sender_not_authorized')
  if sender==sender_pilot.ROBB and (item['lane']=='presse' or version!=sender_pilot.VERSION):raise RuntimeError('robb_scope_not_authorized')
  if parent:
   if transport.addresses(transport.header(parent,'From'))!=[sender] or transport.addresses(transport.header(parent,'To'))!=[item['email']] or transport.header(parent,'Subject')!=draft['subject']:
    raise RuntimeError('original_sender_recipient_or_subject_changed')
  if sender==transport.SENDER:
   raw,expected,sig=super().prepare(item,draft,operation,parent)
   m=BytesParser(policy=email_policy.default).parsebytes(base64.urlsafe_b64decode(raw))
  else:
   identity=next((x for x in self.call('/settings/sendAs')['sendAs'] if x['sendAsEmail'].lower()==sender),None)
   if not identity or identity.get('verificationStatus')!='accepted' or identity.get('replyToAddress','').lower()!=sender or not identity.get('signature','').strip():raise RuntimeError('robb_signature_or_verified_identity_not_ready')
   signature=identity['signature'].strip()
   sig_text=html.unescape(re.sub('<[^>]+>',' ',re.sub(r'<br\s*/?>','\n',signature)))
   expected=draft['body'].strip()+'\n\n'+sig_text.strip()+'\n'
   m=EmailMessage();m['From']=sender;m['To']=item['email'];m['Subject']=draft['subject']
   m['Message-ID']='<'+operation+'@robinswood.io>';m['X-RBW-Operation']=operation;m['X-RBW-Campaign']=item['campaignId']
   if parent:m['In-Reply-To']=transport.header(parent,'Message-ID');m['References']=transport.header(parent,'Message-ID')
   m.set_content(expected);m.add_alternative('<div>'+html.escape(draft['body']).replace('\n','<br>')+'</div><br>'+signature,subtype='html')
   sig=hashlib.sha256(signature.encode()).hexdigest()
  m.replace_header('X-RBW-Campaign',item['campaignId']);m['Reply-To']=sender
  m['List-Unsubscribe']='<mailto:'+sender+'?subject=STOP>'
  if version==sender_pilot.VERSION:m['X-RBW-Sender-Strategy']=version
  from outbound_sender_guard import expected as check_payload
  raw=base64.urlsafe_b64encode(m.as_bytes()).decode();check_payload(raw)
  return raw,expected,sig
def classify_reply(m,lane):
 text=norm(transport.plain(m.get('payload',{}))+'\n'+m.get('snippet',''));headers={h['name'].lower():h['value'] for h in m.get('payload',{}).get('headers',[])}
 if headers.get('auto-submitted','no').lower()!='no' or any(x in text for x in ['out of office','absence du bureau','reponse automatique','automatic reply']):return 'automatic_reply'
 if any(x in text for x in ['spam','plainte','signaler votre message']):return 'complaint'
 if any(x in text for x in ['unsubscribe','desabonn','ne plus','stop','pas interesse']):return 'opposition'
 if any(x in text for x in ['mailer-daemon','delivery status','undeliver','550 ','adresse introuvable']):return 'bounce'
 if re.search(r'placement payant|tribune payante|publireportage|publi.reportage|advertorial|sponsorise|participation financiere',text):return 'paid_editorial_request'
 # Evidence comes from the new message, never the quoted original invitation.
 if lane=='presse' and re.search(r'\b(interview|article|note d.angle|tribune|podcast)\b',text) and re.search(r'\b(envoy|souhait|interess|prepar|propos|pouvez)\w*',text):return 'editorial_request'
 if lane!='presse' and re.search(r'\b\d+\s*(heure|jour|minute|dossier|facture|devis|euro|€)',text) and re.search(r'\b(flux|process|cout|temps|volume|validation|document|commande|factur|devis)\w*',text):return 'qualified_need'
 if re.search(r'\b(envoy|method|audit|interess|souhait|oui|merci)\w*',text):return 'interest'
 return 'reply_unclassified'
def new_reply_text(m):
 # Conservative quote trimming prevents attribution to the sender's own pitch.
 body=transport.plain(m.get('payload',{})).replace('\r\n','\n')
 lines=[]
 for l in body.splitlines():
  if l.lstrip().startswith('>') or re.match(r'^(Le .+ a écrit|On .+ wrote|From:|De :|[-_]{3,})',l):break
  lines.append(l)
 out=dict(m);out['payload']={'headers':m.get('payload',{}).get('headers',[]),'mimeType':'text/plain','body':{'data':base64.urlsafe_b64encode('\n'.join(lines).encode()).decode()}};out['snippet']=''
 return out
def reply_scan(db: CampaignStateStore, gateway, lane, t, *, sovereign_client=None):
 done=0
 sov=None if allow_legacy_gmail_read() else default_sovereign_client(sovereign_client)
 hist_emails={str(x['email']) for x in db.list_items('historical_thread')}
 scan_rows=[x for x in db.list_items('touch') if x.get('lane')==lane and x.get('state')=='verified' and (x.get('step')=='initial' or (x.get('step')=='followup' and str(x.get('email')) in hist_emails))]
 scan_rows.sort(key=lambda x:str(x.get('created','')),reverse=True)
 for r in scan_rows[:120]:
  messages=search_gmail_artifacts(sov,str(r['email']),limit=50) if sov is not None else gateway.call('/threads/'+str(r['thread'])+'?format=full').get('messages',[])
  for m in messages:
   froms=transport.addresses(transport.header(m,'From'))
   if 'SENT' in m.get('labelIds',[]) or any(s in froms for s in [sender_pilot.PRIMARY,sender_pilot.ROBB]) or db.get_item('reply',str(m['id'])) is not None:continue
   kind=classify_reply(new_reply_text(m),lane)
   if int(m.get('internalDate',0))<=dt(str(r['created'])).timestamp()*1000:continue
   if froms!=[r['email']] and kind!='bounce':continue
   sender,_=sender_pilot.touch_identity(r)
   if kind not in ['bounce','opposition','complaint'] and (m.get('threadId')!=r.get('thread') or sender not in transport.addresses(transport.header(m,'To'))+transport.addresses(transport.header(m,'Cc'))):continue
   evidence={'gmailMessageId':m['id'],'threadId':r.get('thread'),'sourceTextSha256':hashlib.sha256(transport.plain(new_reply_text(m)['payload']).encode()).hexdigest(),'verifiedFrom':froms}
   if db.put_item_if_absent('reply',str(m['id']),{'message_id':m['id'],'email':r['email'],'lane':lane,'kind':kind,'observed':stamp(t),'evidence':json.dumps(evidence)},state=kind,campaign=IDS[lane],recipient_email=str(r['email'])):
    if kind in ['opposition','complaint','bounce']:suppress(str(r['email']),kind,str(m['id']))
    done+=1

 bounce_refs=search_gmail_artifacts(sov,'mailer-daemon postmaster',limit=50) if sov is not None else gateway.search('in:anywhere (from:mailer-daemon OR from:postmaster) newer_than:14d')
 matches_emails=list({str(x['email']) for x in db.list_items('touch') if x.get('lane')==lane and x.get('state')=='verified'})
 for ref in bounce_refs:
  mid=str(ref['id'])
  if db.get_item('reply',mid) is not None:continue
  m=ref if sov is not None else gateway.get(mid)
  content=transport.plain(m.get('payload',{}))+' '+str(m.get('snippet',''))
  found={x.lower() for x in EMAIL.findall(content)}
  for target_email in matches_emails:
   if target_email not in found:continue
   evidence={'gmailMessageId':mid,'threadId':m.get('threadId'),'exactFailedRecipient':target_email}
   if db.put_item_if_absent('reply',mid,{'message_id':mid,'email':target_email,'lane':lane,'kind':'bounce','observed':stamp(t),'evidence':json.dumps(evidence)},state='bounce',campaign=IDS[lane],recipient_email=target_email):
    suppress(target_email,'bounce',mid);done+=1
 return done
def observe_historical_negative(row,message):
 if 'SENT' in message.get('labelIds',[]):return
 kind=classify_reply(new_reply_text(message),'presse')
 if kind not in ['opposition','complaint','bounce']:return
 sender=transport.addresses(transport.header(message,'From'))
 if sender!=[row['email']] and (kind!='bounce' or row['email'].lower() not in transport.plain(message.get('payload',{})).lower()):return
 suppress(row['email'],kind,message['id'])
def recover_pending(db: CampaignStateStore, gateway, *, sovereign_client=None):
 sov=None if allow_legacy_gmail_read() else default_sovereign_client(sovereign_client)
 for r in [x for x in db.list_items('touch') if x.get('state')!='verified']:
  op=str(r['operation'])
  if sov is not None:
   hits=search_gmail_artifacts(sov,'rfc822msgid:'+op+'@robinswood.io',limit=10)
   matches=[h for h in hits if transport.header(h,'X-RBW-Operation')==op or transport.header(h,'Message-ID')=='<'+op+'@robinswood.io>']
   if len(matches)!=1:raise RuntimeError('unresolved_campaign_effect')
   m=matches[0]
  else:
   found=gateway.search('in:sent rfc822msgid:'+op+'@robinswood.io')
   if len(found)!=1:raise RuntimeError('unresolved_campaign_effect')
   m=gateway.get(found[0]['id'])
  from outbound_sender_guard import verify
  ok,checks=verify(m,str(r['raw']),r.get('thread'))
  if not ok:raise RuntimeError('campaign_effect_verification_failed')
  db.put_item('touch',op,{**r,'state':'verified','gmail_id':m['id'],'thread':m['threadId'],'checks':json.dumps(checks)},state='verified',campaign=IDS[str(r['lane'])],recipient_email=str(r['email']))
def next_item(db: CampaignStateStore, lane, t, c):
 exclusions=suppressed();learn=learning(db,lane,t,c);cap=lane_capacity(db,lane,t,c)[1]
 all_touches=db.list_items('touch');all_replies=db.list_items('reply');all_cands=db.list_items('candidate')
 cands_by_email={str(x['email']):x for x in all_cands}
 legacy_emails={str(x['email']) for x in db.list_items('legacy')}
 touched_accounts={str(cands_by_email[str(x['email'])]['account']) for x in all_touches if str(x['email']) in cands_by_email}
 def available(row,step):return sender_pilot.plan(db,row,step,c,t,cap)[0] is not None
 for em in list(dict.fromkeys(str(r['email']) for r in all_replies if r.get('lane')==lane and r.get('kind') in ('interest','qualified_need','editorial_request'))):
  sent=any(x.get('email')==em and x.get('step')=='reply' for x in all_touches)
  row=cands_by_email.get(em)
  if not sent and row and em not in exclusions and available(row,'reply'):return row,'reply',learn
 q=continuity.policy()
 initial_emails={str(x['email']) for x in all_touches if x.get('step')=='initial'}
 hist_emails={str(x['email']) for x in db.list_items('historical_thread') if x.get('status')=='eligible'}
 rows=[x for x in all_cands if x.get('lane')==lane and x.get('proof') is not None]
 rows.sort(key=lambda x:(0 if str(x['email']) in initial_emails or str(x['email']) in hist_emails else 1,str(x['email'])))
 for r in rows:
  em=str(r['email']);historical=continuity.historical_parent(db,em) if q else None
  if em in exclusions or delivery_blocker(json.loads(str(r['payload'])),t) or (not historical and em in legacy_emails):continue
  proof=json.loads(str(r['proof']))
  if not proof.get('ok') or not 0<=(t-dt(proof['checkedAt'])).total_seconds()<c['proofMaxAgeDays']*86400:continue
  touches=sorted([x for x in all_touches if x.get('email')==em],key=lambda x:str(x.get('created','')))
  if historical and not any(x.get('step')=='followup' for x in touches):
   if str(r['account']) in touched_accounts:continue
   if available(r,'followup'):return r,'followup',learn
   continue
  if not touches:
   if str(r['account']) in touched_accounts:continue
   if available(r,'initial'):return r,'initial',learn
   continue
  initial=next((x for x in touches if x.get('step')=='initial'),None)
  replied=any(x.get('email')==em for x in all_replies)
  if initial and not replied and len(touches)<c['maxTouchesWithoutReply'] and business_days(dt(str(initial['created'])),t)>=10 and available(r,'followup'):return r,'followup',learn
 return None,None,learn
def portfolio_ramp(db: CampaignStateStore, t, c, predecessor_root=None):
 r=c.get('postScotlandRamp')
 info={'phase':'predecessor_active','dailyCap':None,'weeklyCap':None,'reason':'no_post_scotland_authorization'}
 if not r:return info
 predecessor_root=predecessor_root or OPS/'product-campaigns'/r['predecessorCampaignId']
 try:
  sc=read(predecessor_root/'campaign-contract.json');transport.verify_contract(sc)
  limits=sc['limits'];end=limits['lastOutboundDate'];local=t.astimezone(ZoneInfo(limits['timezone']))
  info.update(predecessorCampaignId=sc['campaignId'],predecessorLastOutboundDate=end,
   predecessorScopeSha256=sc['authorization']['scopeSha256'],reason='awaiting_authorized_predecessor_expiry')
  if local.date().isoformat()<=end:return info
  prior_store=open_campaign_store(campaign=sc['campaignId'],namespace='scotland',store=db.backend)
  prior_touches=prior_store.list_items('touch')
  prior_replies=prior_store.list_items('reply')
  if not prior_touches and not prior_replies and legacy_sqlite_read_import_enabled():
   sq=predecessor_root/'campaign-state.sqlite3'
   prior_touches,prior_replies=load_legacy_sqlite_rows_readonly(sq,'SELECT * FROM touches'),load_legacy_sqlite_rows_readonly(sq,'SELECT * FROM replies')
  unknown=sum(1 for x in prior_touches if not x.get('state') or x.get('state')!='sent_verified')
  adverse=sum(1 for x in prior_replies if (x.get('kind_value') or x.get('kind')) in ('bounce','complaint','delivery_failure'))
  info.update(predecessorUnknownEffects=unknown,predecessorAdverseSignals=adverse)
  if unknown or adverse:info['reason']='predecessor_unknown_effect' if unknown else 'predecessor_adverse_signal_requires_review';return info
 except Exception as e:info['reason']='predecessor_completion_unproven:'+type(e).__name__;return info
 effects=db.list_items('touch')
 if any(x.get('state')!='verified' for x in effects):info.update(phase='blocked',reason='portfolio_unknown_gmail_effect');return info
 day=t.astimezone(ZoneInfo(c['timezone'])).date();monday=day-timedelta(days=day.weekday())
 daily_used=sum(dt(str(x['created'])).astimezone(ZoneInfo(c['timezone'])).date()==day for x in effects)
 weekly_used=sum(monday<=dt(str(x['created'])).astimezone(ZoneInfo(c['timezone'])).date()<=day for x in effects)
 days={}
 for x in effects:
  created=dt(str(x['created']));d=created.astimezone(ZoneInfo(c['timezone'])).date()
  if created.astimezone(ZoneInfo(limits['timezone'])).date().isoformat()>end and d<day and d.weekday()<5:days[d]=days.get(d,0)+1
 healthy=sorted(d.isoformat() for d,n in days.items() if n>=r['minimumVerifiedEffectsPerHealthyDay'])
 adverse=sum(1 for x in db.list_items('reply') if x.get('kind') in ('bounce','complaint'))
 steady=len(healthy)>=r['healthyCompletedBusinessDays'] and not adverse
 info.update(phase='steady_30' if steady else 'initial_20',reason='verified_predecessor_expiry',dailyCap=r['steadyDailyMax'] if steady else r['dailyMax'],weeklyCap=r['steadyWeeklyMax'] if steady else r['weeklyMax'],laneDailyMax=r['steadyLaneDailyMax'] if steady else r['laneDailyMax'],dailyUsed=daily_used,weeklyUsed=weekly_used,healthyCompletedDays=healthy,adverseSignalsPreserved=adverse,countsRepliesAndFollowups=True)
 return info

def lane_capacity(db: CampaignStateStore, lane, t, c):
 effects=[x for x in db.list_items('touch') if x.get('lane')==lane];all_replies=[x for x in db.list_items('reply') if x.get('lane')==lane]
 local=t.astimezone(ZoneInfo('Europe/Paris'));day=local.date();monday=day-timedelta(days=day.weekday())
 learn=learning(db,lane,t,c);matured=sum(x['matured'] for x in learn['variants'].values());qualified=sum(x['qualified'] for x in learn['variants'].values())
 adverse=sum(1 for r in all_replies if r.get('kind') in ('bounce','complaint'));bounces=[str(r['observed']) for r in all_replies if r.get('kind')=='bounce' and r.get('observed')]
 bounce=max(bounces) if bounces else None
 if any(r.get('kind')=='complaint' for r in all_replies):return False,'complaint_pause'
 if bounce:
  key='recovery_epoch_'+lane;epoch=db.get_metadata(key);recovered=bool(epoch and json.loads(epoch)['afterBounce']==bounce)
  if not recovered:
   eligible=[];touched_em={str(x['email']) for x in db.list_items('touch')};legacy_em={str(x['email']) for x in db.list_items('legacy')}
   if (t-dt(bounce)).total_seconds()>=c['autoRecovery']['cooldownDays']*86400:
    for row in db.list_items('candidate'):
     em=str(row['email'])
     if row.get('lane')!=lane or not row.get('proof') or em in touched_em or em in legacy_em:continue
     proof=json.loads(str(row['proof']))
     if proof.get('ok') and proof.get('smtpVerified') is True and dt(proof['checkedAt'])>dt(bounce) and 0<=(t-dt(proof['checkedAt'])).total_seconds()<7*86400 and em not in suppressed() and not delivery_blocker(json.loads(str(row['payload'])),t):eligible.append(em)
   if len(eligible)<c['autoRecovery']['minimumFreshSmtpContacts']:return False,'new_cohort_bounce_pause_awaiting_independent_smtp_proofs'
   db.set_metadata(key,json.dumps({'activatedAt':stamp(t),'afterBounce':bounce,'freshContactHashes':[digest(e) for e in eligible],'historicalMetricsPreserved':True}));recovered=True
  if recovered:
   for row in db.list_items('candidate'):
    if row.get('lane')!=lane or not row.get('proof'):continue
    proof=json.loads(str(row['proof']))
    if proof.get('smtpVerified') is not True and proof.get('ok'):
     proof['ok']=False;proof['reason']='recovery_requires_independent_smtp_proof'
     db.put_item('candidate',email_sha256(str(row['email'])),{**row,'proof':json.dumps(proof),'reason':proof['reason']},state=str(proof['reason']),campaign=IDS[lane],recipient_email=str(row['email']))
 ramp=portfolio_ramp(db,t,c)
 if ramp['phase']=='blocked':return False,ramp['reason']
 active=ramp['phase'] in ['initial_20','steady_30']
 daily=ramp['laneDailyMax'][lane] if active and not adverse else c['lanes'][lane]['dailyMax'] if matured>=10 and qualified>=1 and not adverse else c['canaryDailyMax']
 weekly=(ramp['laneDailyMax'][lane]*5) if active else c['lanes'][lane]['weeklyMax']
 nday=sum(dt(str(x['created'])).astimezone(ZoneInfo('Europe/Paris')).date()==day for x in effects);nweek=sum(dt(str(x['created'])).astimezone(ZoneInfo('Europe/Paris')).date()>=monday for x in effects)
 portfolio_ok=not active or (ramp['dailyUsed']<ramp['dailyCap'] and ramp['weeklyUsed']<ramp['weeklyCap'])
 return nday<daily and nweek<weekly and portfolio_ok,{'dailyCap':daily,'dailyUsed':nday,'weeklyCap':weekly,'weeklyUsed':nweek,'historicalMetricsReset':False,'portfolioRamp':ramp}
def audience_counts(db: CampaignStateStore, lane, t, c):
 all_cands=db.list_items('candidate');rows=[x for x in all_cands if x.get('lane')==lane]
 legacy={str(r['email']) for r in db.list_items('legacy')}
 blocked=suppressed();qualified=[]
 for r in rows:
  if r['email'] in legacy or r['email'] in blocked or not r.get('proof'):continue
  proof=json.loads(str(r['proof']))
  if proof.get('ok') is True and proof.get('checkedAt') and 0<=(t-dt(proof['checkedAt'])).total_seconds()<c['proofMaxAgeDays']*86400:qualified.append(r)
 all_touches=db.list_items('touch')
 contacted={str(r['email']) for r in all_touches}
 cands_by_email={str(x['email']):x for x in all_cands}
 touched_accounts={str(cands_by_email[str(r['email'])]['account']) for r in all_touches if str(r['email']) in cands_by_email}
 return {'reserve':len(rows),'qualified':len(qualified),'readyForInitial':sum(r['email'] not in contacted and r['account'] not in touched_accounts for r in qualified),
  'historicalContactsExcluded':len(legacy),'laneHistoricalReserveExcluded':sum(r['email'] in legacy for r in rows)}
def run(lane,apply=False,research_only=False,root=ROOT,c=None,gateway=None,t=None,research_batch=2,maintain=False,*,store=None,sovereign_client=None):
 assert lane in LANES;report_id=IDS[lane]+('-maintenance' if maintain else '');c=c or contract();t=t or now();root.mkdir(parents=True,exist_ok=True)
 sov=None if allow_legacy_gmail_read() else default_sovereign_client(sovereign_client)
 with (root/'campaign.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX);db=db_open(root,store=store)
  try:
   q=continuity.policy()
   if q:assert q['authorization']['campaignScopeSha256']==c['authorization']['scopeSha256'],'queue_campaign_scope_changed'
   import_reserves(db)
   historical_audit={}
   if maintain and q:
    gateway=gateway or Gateway()
    historical_audit=continuity.audit_historical(db,gateway,lane,t,suppressed(),business_days,q,observe_historical_negative,sovereign_client=sov)
   research_result=research(db,t,research_batch,lane) if research_batch else {}
   counts=audience_counts(db,lane,t,c)
   status='outside_business_window';sent=0;reply_count=0
   if research_only or maintain:
    if maintain:
     gateway=gateway or Gateway();recover_pending(db,gateway,sovereign_client=sov);reply_count=reply_scan(db,gateway,lane,t,sovereign_client=sov)
    key='registry_last_day_'+lane;prior=db.get_metadata(key)
    added=0
    coverage=continuity.coverage(db,lane,t,c,counts,q)
    refill=continuity.refill_allowed(db,lane,t,coverage['refillRequired'],q) if q else False
    if lane!='presse' and (refill if q else (not prior or prior!=t.date().isoformat())):
     db.set_metadata(key,t.date().isoformat())
     try:added=reserve_national(db,t,lane)
     except Exception:research_result['national_registry_unavailable_backoff']=1
    discovered=(discover_company(db,t,lane=lane,retry_hours=q['discoveryRetryHours']) if q else discover_company(db,t)) if lane!='presse' else {'checked':0,'addedContacts':0}
    research_result.update(companyDiscovery=discovered,historicalThreadAudit=historical_audit)
    counts=audience_counts(db,lane,t,c)
    status='maintenance_no_send';counts['nationalCompanyReservesAdded']=added;counts['publicContactsDiscovered']=discovered['addedContacts']
   elif in_window(t,c) and apply:
    gateway=gateway or Gateway();recover_pending(db,gateway,sovereign_client=sov);reply_count=reply_scan(db,gateway,lane,t,sovereign_client=sov)
    capacity,cap=lane_capacity(db,lane,t,c);row,step,learn=next_item(db,lane,t,c)
    status='lane_cap_reached' if not capacity else 'awaiting_qualified_contact' if not row else 'prepared'
    if capacity and row:
     item=json.loads(str(row['payload']));item['campaignId']=IDS[lane]
     sender,version=sender_pilot.plan(db,row,step,c,t,cap)
     if not sender:raise RuntimeError('sender_capacity_changed')
     item['_sender']=sender;item['_sender_strategy_version']=version
     learn=learning(db,lane,t,c,sender,version) if c.get('senderPilot') else learn
     v=choose_variant(str(row['email']),learn)
     parent_row=next((x for x in db.list_items('touch') if x.get('email')==row['email'] and x.get('step')=='initial' and x.get('state')=='verified'),None)
     historical_parent=continuity.historical_parent(db,str(row['email'])) if q and parent_row is None and step!='initial' else None
     if historical_parent:parent_row={'gmail_id':historical_parent['message_id'],'subject':historical_parent['subject'],'thread':historical_parent['thread']}
     parent=(find_gmail_artifact_by_id(sov,str(parent_row['gmail_id'])) if sov is not None else gateway.get(str(parent_row['gmail_id']))) if parent_row and step!='initial' else None
     if parent:
      from outbound_sender_guard import verify as verify_parent
      if historical_parent:
       verified=continuity.validate_parent(parent,historical_parent)
       if step=='followup' and not continuity.no_other_relationship(gateway,historical_parent,observe_historical_negative,sovereign_client=sov):continuity.hold(db,historical_parent,'historical_reply_or_later_touch_before_send')
      else:verified,checks=verify_parent(parent,str(parent_row['raw']),parent_row.get('thread'))
      if not verified:
       if historical_parent:continuity.hold(db,historical_parent,'original_conversation_effect_changed')
       raise RuntimeError('original_conversation_effect_changed')
     if step=='initial':
      prior_sent=([m for m in search_gmail_artifacts(sov,str(row['email']),limit=10) if 'SENT' in m.get('labelIds',[])] if sov is not None else gateway.search('in:sent to:'+str(row['email'])))
      if prior_sent:
       append_legacy(db,{'email':row['email'],'status':'prior_contact_found_in_gmail','campaignId':'gmail_history'})
       status='historical_contact_deduplicated';row=None
     if row is None:
      report={'generatedAt':stamp(now()),'capabilityId':report_id,'ok':True,'status':status,'summary':status,'counts':{**counts,'sentNow':0},'blockingReasons':[],'artifacts':{'pgTable':'orion.campaign_state_touches'}}
      save(OPS/(report_id+'-last.json'),report);save(root/(lane+('-maintenance' if maintain else '')+'-last.json'),report);return report
     d=draft(item,v,step,str(parent_row['subject']) if parent else None)
     op='rbw-eg-'+hashlib.sha256((str(row['email'])+'|'+step+'|'+c['copyVersion']).encode()).hexdigest()[:32]
     raw,expected,sig=gateway.prepare(item,d,op,parent)
     if c.get('senderPilot'):sender_pilot.bind(db,row,sender,version,t)
     thread=parent_row.get('thread') if parent else None
     from outbound_sender_guard import SenderGuardBlocked
     touch_rec={'operation':op,'email':row['email'],'lane':lane,'step':step,'variant':v,'copy_version':c['copyVersion'],'created':stamp(now()),'state':'reserved','raw':raw,'expected':expected,'subject':d['subject'],'gmail_id':None,'thread':thread,'checks':None}
     db.put_item('touch',op,touch_rec,state='reserved',campaign=IDS[lane],recipient_email=str(row['email']))
     try:
      result=gateway.send(raw,thread)
      from outbound_sender_guard import verify
      actual=gateway.get(result['id']);ok,checks=verify(actual,raw,thread)
      if not ok:raise RuntimeError('end_user_effect_unverified')
      db.put_item('touch',op,{**touch_rec,'state':'verified','gmail_id':actual['id'],'thread':actual['threadId'],'checks':json.dumps(checks)},state='verified',campaign=IDS[lane],recipient_email=str(row['email']))
      status='sent_verified';sent=1
     except SenderGuardBlocked as e:
      if not e.write_attempted:
       db.delete_item('touch',op);status=str(e)
      else:raise
   else:cap=lane_capacity(db,lane,t,c)[1]
   report={'generatedAt':stamp(now()),'contractVersion':'robinswood-evergreen-france-v1','capabilityId':report_id,
    'ok':True,'status':status,'mode':'apply' if apply else 'dry_run','counts':{**counts,'sentNow':sent,'newReplies':reply_count},
    'summary':lane+': '+status+'; sends='+str(sent),'blockingReasons':[] if status not in ['awaiting_qualified_contact'] else ['fresh_primary_qualification_required'],
    'warningReasons':['historical_HDF_bounces_5_of_48_preserved','SENT_is_not_inbox_delivery','recovery_canary_one_per_lane_per_day_preserved'],
    'queueCoverage':continuity.coverage(db,lane,t,c,audience_counts(db,lane,t,c),q),'queuePolicyVersion':q['version'] if q else None,'research':research_result,'learning':learning(db,lane,t,c),'yearRound':True,'endDate':None,
    'artifacts':{'pgTable':'orion.campaign_state_touches','contract':str(POLICY)},
    'systemsOfRecord':{'classification':'none','crmWrites':0,'gmailProof':'exact_SENT_message_thread_body_signature'},
    'durability':{'idempotency':'email_step_copy_version_operation','unknownEffect':'pause_and_reconcile_no_retry'},
    'senderSharedCaps':{'daily':40,'weekly':200,'hourly':6,'intervalSeconds':600},'senderPilot':c.get('senderPilot'),'senderPilotDailyUsage':sender_pilot.daily_usage(db,t) if c.get('senderPilot') else None,'authorizationScopeSha256':c['authorization']['scopeSha256'],'laneCapacity':lane_capacity(db,lane,t,c)[1]}
   save(OPS/(report_id+'-last.json'),report);save(root/(lane+('-maintenance' if maintain else '')+'-last.json'),report);return report
  except continuity.HistoricalHold as err:
   report={'generatedAt':stamp(now()),'capabilityId':report_id,'ok':True,'status':'historical_followup_held','summary':str(err),'counts':{**counts,'sentNow':0},'blockingReasons':[str(err)],'queuePolicyVersion':q['version'],'queueCoverage':continuity.coverage(db,lane,t,c,audience_counts(db,lane,t,c),q),'authorizationScopeSha256':c['authorization']['scopeSha256']}
   save(OPS/(report_id+'-last.json'),report);save(root/(lane+('-maintenance' if maintain else '')+'-last.json'),report);return report
  finally:
   if store is None:db.close()
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--lane',choices=LANES,required=True);ap.add_argument('--apply',action='store_true');ap.add_argument('--research-only',action='store_true');ap.add_argument('--maintain',action='store_true');ap.add_argument('--research-batch',type=int,default=2);args=ap.parse_args()
 try:
  r=run(args.lane,args.apply,args.research_only,research_batch=max(0,min(args.research_batch,6)),maintain=args.maintain)
  print(json.dumps({k:r[k] for k in ['ok','status','counts','summary']},ensure_ascii=False));return 0
 except Exception as e:
  r={'generatedAt':stamp(now()),'capabilityId':IDS[args.lane]+('-maintenance' if args.maintain else ''),'ok':False,'status':'blocked_fail_closed','summary':str(e)[:220],'blockingReasons':[type(e).__name__+':'+str(e)[:220]],'counts':{'sentNow':0},'artifacts':{'state':str(ROOT/'campaign-state.sqlite3')}}
  save(OPS/(IDS[args.lane]+('-maintenance' if args.maintain else '')+'-last.json'),r);print(json.dumps(r));return 2
if __name__=='__main__':raise SystemExit(main())
