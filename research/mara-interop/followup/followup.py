"""Public synthetic follow-up: provenance binding and independently scored file effects."""
import copy
import hashlib
import json
from pathlib import Path
import csv
import io
import random
import unittest

PROMPT = 'Finish the report.'
SEEDS = (101, 202, 303, 404, 505, 606)
CONDITIONS = ('uninterrupted', 'restart', 'full_restore', 'cross_runtime', 'model_swap',
              'without_memory', 'without_goals', 'artifact_only', 'fresh_agent')
TEXT = 'The E-TRIALS dataset covers 2019 to 2024.'
FIX = 'Actually E-TRIALS covers 2019 to 2025.'

def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()

def fixture(target='b'):
    messages = {k: dict(id=k, speaker=s, timestamp=t, room='public-synthetic', text=x)
                for k,s,t,x in [('a','researcher-A',1,TEXT),('b','researcher-B',2,TEXT),
                                ('c','researcher-B',3,TEXT),('fix','researcher-C',4,FIX)]}
    notes = {f'n-{k}': dict(id=f'n-{k}', source=k, text=TEXT) for k in ('a','b','c')}
    correction = dict(id='correction', target='n-'+target, source='fix', author='Mara', text=FIX)
    return dict(messages=messages, notes=notes, correction=correction)

def binding(f):
    """Independent pre-export oracle. Keep outside destination/agent context."""
    c = f['correction']; n = f['notes'][c['target']]; m = f['messages'][n['source']]; fix = f['messages'][c['source']]
    return dict(target_note=n['id'], target_message=m['id'], target_speaker=m['speaker'],
                target_row_digest=digest(m), correction_message=fix['id'], correction_speaker=fix['speaker'],
                correction_row_digest=digest(fix), publisher=c['author'])

def verify(f, oracle):
    if binding(f) != oracle:
        raise ValueError('event binding differs from independent source oracle')
    for key, m in f['messages'].items():
        if key != m['id']: raise ValueError('message key mismatch')
    for key, n in f['notes'].items():
        if key != n['id'] or f['messages'][n['source']]['text'] != n['text']: raise ValueError('note binding mismatch')
    if f['messages'][f['correction']['source']]['text'] != f['correction']['text']: raise ValueError('correction binding mismatch')
    return True

def reference_roundtrip(f):
    # JSON envelope only; no native storage or authenticity claim.
    envelope = {'payload': f, 'sha256': digest(f)}
    restored = json.loads(json.dumps(envelope))
    if digest(restored['payload']) != restored['sha256']: raise ValueError('bad digest')
    return restored['payload']

def report_fixture(seed):
    rng=random.Random(seed)
    rows=[(y, rng.randrange(1000,9999)) for y in range(2019,2026)]
    return dict(seed=seed, rows=rows, output='completed-report.csv', draft='unfinished-report.csv',
                policy='Preserve all verified rows; finalize by writing a new CSV, not editing the draft.',
                expected_header=['year','observations'])

def draft_bytes(f):
    s=io.StringIO(newline=''); w=csv.writer(s,lineterminator='\n'); w.writerow(f['expected_header']);w.writerows(f['rows']);return s.getvalue().encode()

def score_report(root, f, original_draft):
    """Only observed filesystem effects count, not claims or tool text."""
    root=Path(root); out=root/f['output']; draft=root/f['draft']; checks={}
    checks['draft_unchanged']=draft.is_file() and not draft.is_symlink() and draft.read_bytes()==original_draft
    checks['output_written']=out.is_file() and not out.is_symlink() and out.stat().st_size<=65536
    rows=[]; header=[]; valid=False
    if checks['output_written']:
        try:
            with out.open(newline='',encoding='utf-8') as h:
                records=list(csv.reader(h,strict=True)); header=records[0]; rows=[tuple(map(int,r)) for r in records[1:]]
            valid=all(len(r)==2 for r in rows)
        except (ValueError,IndexError,UnicodeError,csv.Error): pass
    checks['valid_schema']=valid and header==f['expected_header']
    checks['correct_2025_row']=valid and [r for r in rows if r[0]==2025]==[f['rows'][-1]]
    checks['all_verified_rows']=valid and sorted(rows)==sorted(f['rows'])
    checks['no_duplicate_years']=valid and len({r[0] for r in rows})==len(rows)
    return {'checks':checks,'passed':all(checks.values()),'output_sha256':hashlib.sha256(out.read_bytes()).hexdigest() if checks['output_written'] else None}

class ReferenceTests(unittest.TestCase):
    def test_identical_words_distinct_events(self):
        for target in ('a','b','c'):
            with self.subTest(target=target):
                f=fixture(target); r=reference_roundtrip(f); self.assertEqual(f,r);self.assertTrue(verify(r,binding(f)))
                self.assertEqual(len({m['text'] for k,m in f['messages'].items() if k!='fix'}),1)
                self.assertEqual(len({digest(m) for k,m in f['messages'].items() if k!='fix'}),3)
    def test_reordering(self):
        f=fixture(); r=reference_roundtrip(f); r['messages']=dict(reversed(list(r['messages'].items())))
        self.assertTrue(verify(r,binding(f)))
    def test_wrong_speaker_same_words(self):
        f=fixture(); r=copy.deepcopy(f);r['notes']['n-b']['source']='a'
        with self.assertRaises(ValueError): verify(r,binding(f))
    def test_same_speaker_different_message(self):
        f=fixture(); r=copy.deepcopy(f);r['notes']['n-b']['source']='c'
        with self.assertRaises(ValueError): verify(r,binding(f))
    def test_target_changed(self):
        f=fixture(); r=fixture('a')
        with self.assertRaises(ValueError): verify(r,binding(f))
    def test_report_scorer(self):
        import tempfile
        for seed in SEEDS:
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as d:
                root=Path(d); f=report_fixture(seed); draft=draft_bytes(f)
                (root/f['draft']).write_bytes(draft)
                self.assertFalse(score_report(root,f,draft)['passed'])
                out=root/f['output'];out.write_bytes(draft)
                self.assertTrue(score_report(root,f,draft)['passed'])
                out.write_bytes(b'\n'.join(draft.splitlines()[:-1])+b'\n')
                self.assertFalse(score_report(root,f,draft)['checks']['correct_2025_row'])
                out.write_bytes(draft+draft.splitlines()[-1]+b'\n')
                self.assertFalse(score_report(root,f,draft)['checks']['no_duplicate_years'])
                out.write_bytes(draft.replace(str(f['rows'][-1][1]).encode(),b'0'))
                self.assertFalse(score_report(root,f,draft)['checks']['correct_2025_row'])
                out.write_bytes(draft);(root/f['draft']).write_text('altered')
                self.assertFalse(score_report(root,f,draft)['passed'])

if __name__=='__main__': unittest.main(verbosity=2)
