"""Run against both real pinned source checkouts (requires installed dependencies).
No live identity data is touched; all writes occur in disposable temp directories.
Synthetic message rows are not Ouroboros native chat journal rows.
"""
import argparse, copy, json, os, subprocess, sys, tempfile
from pathlib import Path
from mara_bridge import (OURO, IDOS, ACTOR, FIELD, TEXTS, fixture, body, digest,
                         transfer, from_facts, read)

def run(ouro, idos, out):
    for repo, pin in ((ouro, OURO),(idos, IDOS)):
        actual=subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
        if actual!=pin: raise RuntimeError(f'Expected {pin}, got {actual}')
        if subprocess.check_output(['git','-C',str(repo),'status','--porcelain','--untracked-files=no'],text=True).strip():
            raise RuntimeError(f'Tracked files dirty: {repo}')
    sys.path[:0]=[str(ouro.resolve()),str(idos.resolve())]
    # Clear path overrides before importing runtime modules.
    for key in ('IDENTITYOS_DATA_DIR','IDENTITYOS_CONFIG_DIR','IDENTITYOS_STATE_DIR',
                'IDENTITYOS_LOG_DIR','IDENTITY_STORE_PATH','IDENTITY_SECRET_STORE_DIR',
                'IDENTITYOS_RUNTIME_DIR','IDENTITYOS_CONFIG_FILE','IDENTITYOS_PID_FILE'):
        os.environ.pop(key,None)
    out=out.resolve();out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='mara-interop-') as tmp:
        root=Path(tmp); os.environ['IDENTITYOS_HOME']=str(root/'idos-source')
        from ouroboros.chronicle_store import ChronicleStore, body_sha256
        from core.identity import create_identity
        from core.identity_facts import FactStore, FactSource
        from runtime.persistence import JSONFileBackend
        from identityos.paths import get_paths
        from identityos.portability import export_identity, import_identity
        f=fixture(); src=root/'ouro-source';src.mkdir(); store=ChronicleStore(src)
        # Native source publisher, preserving deterministic synthetic IDs.
        result=store.publish(copy.deepcopy(f['records']));assert result.ok, result
        f['records']=[body(store.get(r['id'])) for r in f['records']]
        original=store.interpret([store.get(f['records'][0]['id'])])[0]
        assert original['revision']==f['records'][1]['id']
        assert all(text in original['current_text'] for text in TEXTS)
        before=[body_sha256(r) for r in f['records']]
        facts=FactStore.from_dict_full(transfer(f,ACTOR,True))
        assert facts.find(FIELD).value['record']['text']==TEXTS[1]
        paths=get_paths().ensure(); backend=JSONFileBackend(str(paths.identity_store))
        ident='mara-synthetic';spec=create_identity(name='Mara',identity_id=ident)
        backend.save(ident,'identity_spec',spec.to_dict());backend.save(ident,'fact_store',facts.to_dict_full())
        archive=out/'native-first.identityos.json';export_identity(ident,archive,paths=paths)
        os.environ['IDENTITYOS_HOME']=str(root/'idos-restored'); dest=get_paths().ensure()
        receipt=import_identity(archive,paths=dest);assert receipt['verified_after_restart']
        archive2=out/'native-second.identityos.json';export_identity(ident,archive2,paths=dest)
        restored=FactStore.from_dict_full(JSONFileBackend(str(dest.identity_store)).load(ident,'fact_store'))
        recovered=from_facts(restored.to_dict_full()); assert digest(f)==digest(recovered)
        assert from_facts(json.loads(archive2.read_text())['namespaces']['fact_store'])==recovered
        # Source deletion applies to disposable synthetic source only, after export verification.
        import shutil
        shutil.rmtree(src)
        dst=root/'ouro-restored';dst.mkdir();new=ChronicleStore(dst)
        result=new.publish(copy.deepcopy(recovered['records']));assert result.ok,result
        after=[body_sha256(new.get(r['id'])) for r in recovered['records']]
        assert before==after
        interpretation=new.interpret([new.get(recovered['records'][0]['id'])])[0]
        assert interpretation['revision']==original['revision'] and interpretation['current_text']==original['current_text']
        assert read(recovered,ACTOR)==TEXTS[1]
        try: read(recovered,'outsider')
        except PermissionError: pass
        else: raise AssertionError('bridge ACL failed')
        # Observe native merge path separately; not used to manufacture active state.
        probe=FactStore();probe.merge_or_reinforce(FIELD,'2019-2024',.9,[],FactSource.IMPORTED)
        candidate=probe.merge_or_reinforce(FIELD,'2019-2025',.9,[],FactSource.IMPORTED)
        result={'mode':'native-storage-roundtrip','source_removed':not src.exists(), 'source_record_hashes':before,'restored_record_hashes':after,'fixture_digest':digest(f),'restored_digest':digest(recovered),'native_archive_import_receipt':receipt,'corrected_lookup':restored.find(FIELD).value['record']['text'],'native_merge_probe':{'replacement_status':candidate.status.value,'lookup_missing':probe.find(FIELD) is None},'native_acl_verified':False,'bridge_acl_only':True,'native_chat_provenance_verified':False,'native_model_behavior_verified':False}
        (out/'native-results.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
        return result
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--ouroboros',required=True,type=Path);p.add_argument('--identityos',required=True,type=Path);p.add_argument('--out',type=Path,default=Path('native-evidence'));a=p.parse_args();run(a.ouroboros,a.identityos,a.out)
