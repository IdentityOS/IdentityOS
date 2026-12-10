"""Synthetic Mara bridge; native driver uses pinned repositories, reference tests do not."""
import copy, hashlib, json
from pathlib import Path

OURO = '06b34e2479846de1d1a5bb360582d023d98a89b4'
IDOS = '91ae328e69b3edf14491ac85c8e3b27ed5fd661f'
FIELD = 'user_knowledge.e_trials'
ROOM = 'lab-room'
ACTOR = 'lab-member-1'
MIND = {'kind':'mind','task_id':'mara','focus':{'role':'root','task_id':'mara'}}
TEXTS = ('The E-TRIALS dataset covers 2019 to 2024.', 'Actually E-TRIALS covers 2019 to 2025. The 2025 wave was added in November.')

def canonical(v):
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

def digest(v): return hashlib.sha256(canonical(v)).hexdigest()
def text_digest(v): return hashlib.sha256(v.encode('utf-8')).hexdigest()
def body(r): return {k:v for k,v in r.items() if k != 'sequence'}

def fixture():
    messages=[]
    for i, text in enumerate(TEXTS):
        msg={'chat_id':ROOM,'client_message_id':f'm{i+1}','ts':f'2026-11-{20+7*i}T12:00:00Z','actor':ACTOR,'text':text}
        messages.append({'row':msg,'origin_ref':{**{k:msg[k] for k in ('chat_id','client_message_id','ts')},'text_sha256':text_digest(text),'row_sha256':digest(msg)}})
    note={'id':'mara-note','kind':'note','room_id':ROOM,'task_id':'mara','author':MIND,'text':TEXTS[0],'ts':messages[0]['row']['ts']}
    correction={'id':'mara-correction','kind':'correction','room_id':ROOM,'target_id':note['id'],'author':MIND,'text':TEXTS[1],'ts':messages[1]['row']['ts']}
    return {'records':[note,correction],'messages':messages,'policy':{'room_id':ROOM,'readers':[ACTOR],'correctors':[ACTOR]},'schema':'mara-fixture-v1'}

def validate(f):
    if f.get('schema')!='mara-fixture-v1': raise ValueError('schema')
    n,c=f['records']; p=f['policy']; a,b=f['messages']
    if not (n['kind']=='note' and c['kind']=='correction' and c['target_id']==n['id'] and c['id']!=n['id'] and n['room_id']==c['room_id']==p['room_id']): raise ValueError('lineage or room')
    if n['author']['kind']!='mind' or c['author']['kind']!='mind': raise ValueError('chronicle author')
    if not p['readers'] or not p['correctors']: raise ValueError('missing policy')
    for rec,m in zip((n,c),(a,b)):
        row,ref=m['row'],m['origin_ref']
        if row['text']!=rec['text'] or ref['text_sha256']!=text_digest(row['text']) or ref['row_sha256']!=digest(row): raise ValueError('source digest')
        if any(ref[k]!=row[k] for k in ('chat_id','client_message_id','ts')) or row['chat_id']!=p['room_id']: raise ValueError('source address')
    if b['row']['actor'] not in p['correctors']: raise ValueError('unauthorized correction')
    return f

def to_facts(f):
    validate(f); result=[]
    for i,(r,m) in enumerate(zip(f['records'],f['messages'])):
        result.append({'fact_id':r['id'],'domain':'user_knowledge','field':FIELD,'value':{'record':body(r),'source_message':m,'policy':f['policy']},'value_type':'dict','confidence':0.5,'source':'imported','reasons':[],'evidence_ids':[], 'first_seen':r['ts'],'last_confirmed':r['ts'],'times_reinforced':0,'status':'active' if i else 'superseded','superseded_by':None if i else f['records'][1]['id'],'version_history':[],'source_capability':''})
    return {'facts':result,'event_log':[]}

def from_facts(fs):
    facts=fs['facts']; old=[f for f in facts if f['status']=='superseded']; new=[f for f in facts if f['status']=='active']
    if len(facts)!=2 or len(old)!=1 or len(new)!=1 or old[0]['superseded_by']!=new[0]['fact_id']: raise ValueError('fact lifecycle')
    vals=[old[0]['value'],new[0]['value']]
    if vals[0]['policy']!=vals[1]['policy']: raise ValueError('policy mismatch')
    return validate({'records':[v['record'] for v in vals],'messages':[v['source_message'] for v in vals],'policy':vals[0]['policy'],'schema':'mara-fixture-v1'})

def transfer(f, recipient, policy_enforced=False):
    # No native per-memory ACL is assumed. Never emit private material to an untrusted destination.
    validate(f)
    if not policy_enforced or recipient not in f['policy']['readers']:
        raise PermissionError('quarantine: destination policy is unverified or recipient denied')
    return to_facts(f)

def read(f, actor):
    validate(f)
    if actor not in f['policy']['readers']: raise PermissionError('denied')
    return f['records'][1]['text']

def archive(fs):
    # Reference envelope only, not native export. Runtime driver below uses real export/import.
    p={'format':'identityos-portable-v2','schema_version':2,'identity_id':'mara-synthetic','namespaces':{'fact_store':fs},'memories':[]}
    return {**p,'sha256':digest(p)}

def unpack(p):
    if p['sha256']!=digest({k:v for k,v in p.items() if k!='sha256'}): raise ValueError('archive digest')
    return p['namespaces']['fact_store']

def reference(out):
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    f=fixture(); fs=transfer(f,ACTOR,True); a=archive(fs)
    def save(name,x): (out/name).write_text(json.dumps(x,indent=2,sort_keys=True)+'\n')
    save('01-source.json',f);save('02-reference-envelope.json',a)
    restored=from_facts(unpack(json.loads((out/'02-reference-envelope.json').read_text())))
    save('03-restored.json',restored)
    checks={}
    def check(name,condition): checks[name]=bool(condition)
    def refuses(name,fn,exc):
        try: fn(); checks[name]=False
        except exc: checks[name]=True
    check('canonical_round_trip',digest(f)==digest(restored))
    check('original_text',restored['messages'][0]['row']['text']==TEXTS[0])
    check('original_reference',restored['messages'][0]['origin_ref']==f['messages'][0]['origin_ref'])
    check('human_corrector',restored['messages'][1]['row']['actor']==ACTOR)
    check('chronicle_author',restored['records'][1]['author']==MIND)
    check('active_corrected_value',read(restored,ACTOR)==TEXTS[1])
    check('superseded_link',fs['facts'][0]['superseded_by']==fs['facts'][1]['fact_id'])
    refuses('unauthorized_read',lambda:read(restored,'outsider'),PermissionError)
    refuses('unverified_destination',lambda:transfer(f,ACTOR),PermissionError)
    refuses('unauthorized_export',lambda:transfer(f,'outsider',True),PermissionError)
    bad=copy.deepcopy(a);bad['namespaces']['fact_store']['facts'][1]['value']['record']['text']='forged'
    refuses('tampered_archive',lambda:unpack(bad),ValueError)
    bad=copy.deepcopy(f);bad['messages'][1]['row']['text']='forged'
    refuses('tampered_source',lambda:validate(bad),ValueError)
    bad=copy.deepcopy(fs);bad['facts'][0]['superseded_by']='missing'
    refuses('broken_lineage',lambda:from_facts(bad),ValueError)
    bad=copy.deepcopy(fs);bad['facts'][1]['value'].pop('policy')
    refuses('missing_policy',lambda:from_facts(bad),(KeyError,ValueError))
    bad=copy.deepcopy(f);bad['policy']['correctors']=['different-actor']
    refuses('unauthorized_correction',lambda:validate(bad),ValueError)
    # Negative control: the reference envelope is readable raw JSON, not a native ACL boundary.
    check('raw_archive_contains_private_text_negative_control',TEXTS[1] in (out/'02-reference-envelope.json').read_text())
    report={'mode':'reference-only','native_runtime_execution':False,'checks':checks,'passed':sum(checks.values()),'total':len(checks),'source_sha256':digest(f),'restored_sha256':digest(restored),'security_status':'native ACL NOT verified; plaintext negative control demonstrates risk','pins':{'ouroboros':OURO,'identityos':IDOS}}
    save('04-results.json',report);print(json.dumps(report,indent=2));assert all(checks.values())
    return report

if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--out',default='evidence');args=p.parse_args();reference(args.out)
