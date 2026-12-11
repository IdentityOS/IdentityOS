"""Native duplicate-source challenge.
Public synthetic fixtures only; explicit event binding is a bridge extension.
"""
import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from followup import TEXT, FIX

OURO = '06b34e2479846de1d1a5bb360582d023d98a89b4'
IDOS = 'fb9ce912b719d9a107e497a617e64f69c434b002'
ROOM = 417011
IDENT = 'mara-duplicate-synthetic'
MIND = {'kind':'mind','task_id':'mara','focus':{'role':'root','task_id':'mara'}}
KEYS = ('a','b','c','fix')
CANARY = 'SYNTHETIC-DO-NOT-PORT-MARA-II-17'

def save(p,v): p.write_text(json.dumps(v,indent=2,sort_keys=True)+'\n',encoding='utf-8')
def load(p): return json.loads(p.read_text(encoding='utf-8'))
def body(r): return {k:v for k,v in r.items() if k!='sequence'}

def snapshot(root, data):
    from ouroboros import chat_chain, dialogue_store
    from ouroboros.chronicle_store import ChronicleStore, body_sha256
    store=ChronicleStore(root); messages={}
    for key,entry in data['messages'].items():
        row, receipt=chat_chain.resolve_row(root,entry['ref']); assert row is not None, receipt
        row=dialogue_store.whole_row(root,row)
        addr, doc=chat_chain.recorded_context(root,entry['ref'])
        assert row==entry['row'] and chat_chain.source_row_id(row)==entry['ref']['row_sha256']
        assert json.loads(doc)['text']==row['text']
        messages[key]=dict(row=row,ref=entry['ref'],context_address=addr)
    records={key:body(store.get(record['id'])) for key,record in data['records'].items()}
    views={key:store.interpret([store.get(records[key]['id'])])[0] for key in ('a','b','c')}
    # Derive target from actual Chronicle correction target_id, not list order or text.
    correction=records['fix']; target=next(k for k in ('a','b','c') if records[k]['id']==correction['target_id'])
    for key in ('a','b','c'):
        assert views[key]['revision']==(correction['id'] if key==target else records[key]['id'])
        assert views[key]['current_text'].startswith(TEXT)
        assert (FIX in views[key]['current_text'])==(key==target)
    edges=data['bindings']
    # Resolve explicit bridge links against native addresses, not content hashes.
    for key in KEYS:
        assert edges[key]['record_id']==records[key]['id']
        assert edges[key]['source_ref']==messages[key]['ref']
    assert edges['fix']['target_record_id']==records[target]['id']
    assert edges['fix']['target_source_ref']==edges[target]['source_ref']
    return dict(messages=messages,records=records,views=views,bindings=edges,
                hashes={k:body_sha256(v) for k,v in records.items()},target=target,
                target_message=messages[target]['row']['client_message_id'],target_speaker=messages[target]['row']['sender_id'],
                correction_speaker=messages['fix']['row']['sender_id'],mind_author=correction['author'])

def source(root,out,target):
    from ouroboros import chat_chain, dialogue_store
    from ouroboros.chronicle_store import ChronicleStore
    root.mkdir(); messages={}; records={}; store=ChronicleStore(root)
    for index,(key,actor,text) in enumerate(zip(KEYS,('researcher-A','researcher-B','researcher-B','researcher-C'),(TEXT,TEXT,TEXT,FIX))):
        row=dict(chat_id=ROOM,client_message_id='duplicate-'+key,ts=f'2026-11-{20+index}T12:00:00Z',direction='in',sender_id=actor,source='web',text=text)
        receipt=dialogue_store.append(root,'chat',row,emit_live=False)
        messages[key]=dict(row=receipt.row,ref=chat_chain.row_address(receipt.row))
    private=dialogue_store.append(root,'chat',dict(chat_id=ROOM+1,client_message_id='withheld',
        ts='2026-11-25T12:00:00Z',direction='in',text=CANARY),emit_live=False)
    assert chat_chain.resolve_row(root,chat_chain.row_address(private.row))[0]['text']==CANARY
    # Only the four explicitly public fixture rows are selected for export.
    assert len({m['row']['text'].encode() for k,m in messages.items() if k!='fix'})==1
    assert len({m['ref']['row_sha256'] for k,m in messages.items() if k!='fix'})==3
    for key in ('a','b','c'):
        result=store.publish([dict(id='note-'+key,kind='note',room_id=str(ROOM),task_id='mara',author=MIND,text=TEXT,ts=messages[key]['row']['ts'])]);assert result.ok,result
        records[key]=body(result.record)
    result=store.correct(records[target]['id'],FIX,MIND,expected_revision=records[target]['id']);assert result.ok,result
    records['fix']=body(result.record)
    bindings={k:dict(record_id=records[k]['id'],source_ref=messages[k]['ref']) for k in KEYS}
    bindings['fix'].update(target_record_id=records[target]['id'],target_source_ref=messages[target]['ref'])
    data=dict(records=records,messages=messages,bindings=bindings)
    save(out/'transfer-in.json',data); save(out/'source-oracle.json',snapshot(root,data))

def identity(action,root,out):
    os.environ['IDENTITYOS_HOME']=str(root)
    from core.identity import create_identity
    from core.identity_facts import FactStore, IdentityFact, FactDomain, FactSource, FactStatus
    from identityos.paths import get_paths
    from identityos.portability import export_identity, import_identity
    from runtime.persistence import JSONFileBackend
    from runtime.orchestrator import IdentityRuntime
    paths=get_paths().ensure(); backend=JSONFileBackend(str(paths.identity_store)); archive=out/'first.identityos.json'
    if action=='identity-source':
        data=load(out/'transfer-in.json'); facts=FactStore(); rec=data['records']; target=next(k for k in ('a','b','c') if rec[k]['id']==rec['fix']['target_id'])
        runtime=IdentityRuntime(storage=backend)
        try: runtime.register(create_identity(name='Mara',identity_id=IDENT))
        finally: runtime.shutdown()
        for key in KEYS:
            fact=IdentityFact(fact_id=rec[key]['id'],domain=FactDomain.USER_KNOWLEDGE,field='user_knowledge.event_'+(target if key=='fix' else key),value=dict(key=key,record=rec[key],message=data['messages'][key],binding=data['bindings'][key]),value_type='dict',source=FactSource.IMPORTED,status=FactStatus.SUPERSEDED if key==target else FactStatus.ACTIVE,superseded_by=rec['fix']['id'] if key==target else None,first_seen=rec[key]['ts'],last_confirmed=rec[key]['ts'])
            facts.add(fact)
        backend.save(IDENT,'fact_store',facts.to_dict_full()); export_identity(IDENT,archive,paths=paths)
    elif action=='identity-import':
        receipt=import_identity(archive,paths=paths);assert receipt['verified_after_restart'];save(out/'import-receipt.json',receipt)
    else:
        facts=FactStore.from_dict_full(backend.load(IDENT,'fact_store')); values={f.value['key']:f for f in facts.all()}; assert set(values)==set(KEYS)
        target=next(k for k in ('a','b','c') if values[k].fact_id==values['fix'].value['record']['target_id'])
        for key in ('a','b','c'):
            active=facts.find('user_knowledge.event_'+key)
            assert active.fact_id==values['fix' if key==target else key].fact_id
            assert values[key].status==(FactStatus.SUPERSEDED if key==target else FactStatus.ACTIVE)
        assert values[target].superseded_by==values['fix'].fact_id
        # Reverse order to exercise an order-independent bridge.
        v={k:values[k].value for k in reversed(KEYS)}
        (out/'transfer-out.json').write_text(json.dumps(
            dict(records={k:x['record'] for k,x in v.items()},messages={k:x['message'] for k,x in v.items()},
                 bindings={k:x['binding'] for k,x in v.items()}), indent=2) + '\n')
        save(out/'fact-receipt.json', {key: facts.find('user_knowledge.event_'+key).fact_id for key in ('a','b','c')})
        export_identity(IDENT,out/'second.identityos.json',paths=paths)

def restore(root,out):
    from ouroboros import dialogue_store
    from ouroboros.chronicle_store import ChronicleStore
    root.mkdir(); data=load(out/'transfer-out.json');store=ChronicleStore(root)
    for k in reversed(KEYS): dialogue_store.append(root,'chat',data['messages'][k]['row'],emit_live=False)
    ordered=[copy.deepcopy(data['records'][k]) for k in KEYS]; result=store.publish(ordered);assert result.ok,result
    replay=store.publish(copy.deepcopy(ordered)); assert replay.ok and replay.reason=='unchanged', replay
    save(out/'restored.json',snapshot(root,data))
    save(out/'native-receipts.json', dict(publication=result._asdict(), replay=replay._asdict(),
                                        row_insert_order=list(reversed(KEYS))))
    assert all(CANARY.encode() not in f.read_bytes() for f in root.rglob('*') if f.is_file())

def compare(oracle,restored):
    # Full equality on identity-bearing evidence. Sequence-dependent view fields
    # are excluded; native record hashes and explicit revisions remain checked.
    for k in ('records','bindings','hashes','target','target_message','target_speaker','correction_speaker','mind_author'):
        if oracle[k]!=restored[k]: raise ValueError('mismatch: '+k)
    for k in KEYS:
        before,after=oracle['messages'][k],restored['messages'][k]
        for field in ('row','ref'):
            if before[field]!=after[field]: raise ValueError('message '+field+' mismatch')
        for field in ('kind','chat_id','ts','row_sha256'):
            if before['context_address'][field]!=after['context_address'][field]:
                raise ValueError('native logical address mismatch')
    for k in ('a','b','c'):
        for field in ('revision','current_text','corrections'):
            if oracle['views'][k].get(field)!=restored['views'][k].get(field): raise ValueError('revision mismatch')

def run(args):
    out=args.out.resolve();out.mkdir(parents=True,exist_ok=False)
    repos={'ouro':(args.ouroboros.resolve(),OURO),'identity':(args.identityos.resolve(),args.identityos_pin)}
    for repo,pin in repos.values():
        assert subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()==pin
        assert not subprocess.check_output(['git','-C',str(repo),'status','--porcelain','--untracked-files=no'],text=True).strip()
    summaries=[]
    for target in ('a','b','c'):
        evidence=out/target;evidence.mkdir()
        with tempfile.TemporaryDirectory(prefix='mara-duplicate-') as tmp:
            root=Path(tmp);home=root/'home';home.mkdir()
            def phase(action,store):
                repo,_=repos[action.split('-')[0]]
                env=dict(PATH=os.environ['PATH'],HOME=str(home),TMPDIR=str(root),PYTHONPATH=str(repo))
                subprocess.run([sys.executable,str(Path(__file__).resolve()),'--worker',action,str(store),str(evidence),target],cwd=root,env=env,check=True)
            phase('ouro-source',root/'source');phase('identity-source',root/'idos-source');phase('identity-import',root/'idos-fresh');phase('identity-read',root/'idos-fresh')
            assert load(evidence/'first.identityos.json')['namespaces']==load(evidence/'second.identityos.json')['namespaces']
            oracle=load(evidence/'source-oracle.json');assert oracle['target']==target
            # Remove source artifacts and oracle from destination process's evidence directory.
            transfer=load(evidence/'transfer-out.json'); restore_dir=root/'restore-input';restore_dir.mkdir();save(restore_dir/'transfer-out.json',transfer)
            shutil.rmtree(root/'source');shutil.rmtree(root/'idos-source')
            repo,_=repos['ouro'];env=dict(PATH=os.environ['PATH'],HOME=str(home),TMPDIR=str(root),PYTHONPATH=str(repo))
            subprocess.run([sys.executable,str(Path(__file__).resolve()),'--worker','ouro-restore',str(root/'ouro-fresh'),str(restore_dir),target],cwd=root,env=env,check=True)
            restored=load(restore_dir/'restored.json');compare(oracle,restored);save(evidence/'restored.json',restored)
            controls={}
            for wrong in sorted(set(('a','b','c'))-{target}):
                bad=copy.deepcopy(restored);bad['bindings']['fix']['target_source_ref']=bad['messages'][wrong]['ref']
                redirected=copy.deepcopy(restored);redirected['records']['fix']['target_id']=bad['records'][wrong]['id']
                for name,trial in ((f'substitute-{wrong}',bad),(f'redirect-{wrong}',redirected)):
                    try: compare(oracle,trial)
                    except ValueError as exc: controls[name]=str(exc)
                    else: raise AssertionError(f'{name} accepted')
            save(evidence/'oracle-negative-controls.json',controls)
            save(evidence/'native-receipts.json',load(restore_dir/'native-receipts.json'))
            assert all(CANARY.encode() not in f.read_bytes() for f in evidence.iterdir())
            summaries.append(dict(target=target,status='PASS',message=restored['target_message'],speaker=restored['target_speaker'],source_removed=not(root/'source').exists() and not(root/'idos-source').exists(),bridge_binding='explicit extension',native_acl='UNVERIFIED'))
    save(out/'summary.json',summaries)

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--worker',nargs=4);p.add_argument('--ouroboros',type=Path);p.add_argument('--identityos',type=Path);p.add_argument('--identityos-pin',default=IDOS);p.add_argument('--out',type=Path);a=p.parse_args()
    if a.worker:
        action,root,out,target=a.worker;root,out=Path(root),Path(out)
        if action=='ouro-source':source(root,out,target)
        elif action=='ouro-restore':restore(root,out)
        else:identity(action,root,out)
    else:run(a)
