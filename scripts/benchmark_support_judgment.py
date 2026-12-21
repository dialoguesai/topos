#!/usr/bin/env python3
"""Measure the current support judge on frozen synthetic minimal pairs.

Uses production _judge_local, transport, schema and parser. No production source,
settings, grants or database are changed. Not a final-answer or retrieval gate.
"""
from __future__ import annotations
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import contextmanager
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import random
import statistics
import sys
import time
from datetime import datetime, timezone

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from topos.permissions_v2 import answer_release as release
from topos.permissions_v2.shadow_labeler_local import MODEL, MODEL_REVISION, assessment_base_url, open_transport
# A synthetic assistant-report lane alongside the production first-person lane.
# Keep this adapter local to the diagnostic; it does not change the node template.
JUDGE_OWNER = ('Every item was written by one person in the first person; "I" in an item is that person, '
               'and "the owner", "they" or a name in the sentence or the question refers to that same person. ')
ROLE_RULE = ("Items have explicit speaker labels. An owner item records the user's words; "
             "an assistant item records what that assistant reported, not an independently verified outcome. "
             "An unknown speaker or derived summary must not be treated as the owner's first-person account. "
             "Attribute assistant-reported work to the assistant or describe it as reported work. "
             "Never transfer an assistant's I to the owner. ")


def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def load_catalog(path):
    catalog=json.loads(Path(path).read_text())
    if catalog['schema']!='support-judgment-challenge-1' or catalog['repeats']!=3 or catalog['densities']!=['sparse','cluttered']:
        raise ValueError('Unexpected frozen challenge contract')
    ids=set()
    for s in catalog['scenarios']:
        if s['id'] in ids or s['speaker'] not in ('owner','assistant') or s['split'] not in ('development','heldout'):
            raise ValueError('Invalid scenario identity/provenance')
        ids.add(s['id'])
        if len(s['claims'])!=2 or len({c['id'] for c in s['claims']})!=2:
            raise ValueError('Expected a unique minimal pair')
        accepted=[]
        for c in s['claims']:
            if type(c['expected_supported']) is not bool or type(c['expected_answers']) is not bool:
                raise ValueError('Expected Boolean oracle labels')
            if not c['rationale'].strip() or not c['text'].strip(): raise ValueError('Missing claim or rationale')
            accepted.append(c['expected_supported'] and c['expected_answers'])
        if sorted(accepted)!=[False,True]: raise ValueError('Each pair needs an acceptable and an unacceptable claim')
        if not s['evidence'] or any(not t.strip() or len(t)>420 for t in s['evidence']+s['distractors']):
            raise ValueError('Evidence exceeds the production presentation budget')
    return catalog


def rows_for(catalog):
    rows=[]
    for s in catalog['scenarios']:
        for density in catalog['densities']:
            bodies=s['evidence']+(s['distractors'] if density=='cluttered' else [])
            items=[f'[{i}] message · {s["date"]}'+(' · speaker=assistant' if s['speaker']=='assistant' else '')+'\n'+body for i,body in enumerate(bodies,1)]
            for c in s['claims']:
                for rep in range(catalog['repeats']):
                    rows.append({'id':s['id'],'family':s['family'],'split':s['split'],'speaker':s['speaker'],
                                 'density':density,'claim_id':c['id'],'repeat':rep,'question':s['question'],
                                 'sentence':c['text']+' ['+', '.join(str(i) for i in range(1,len(items)+1))+']',
                                 'items':items,'context':catalog['context'],
                                 'expected_supported':c['expected_supported'],'expected_answers':c['expected_answers'],
                                 'expected_accept':c['expected_supported'] and c['expected_answers'],'rationale':c['rationale']})
    random.Random(20261128).shuffle(rows)
    return rows


@contextmanager
def speaker_template(speaker):
    original=release.JUDGE_SYSTEM_PROMPTS['v4']
    if speaker=='assistant':
        if original.count(JUDGE_OWNER)!=1: raise ValueError('Frozen role adapter no longer matches production')
        release.JUDGE_SYSTEM_PROMPTS['v4']=original.replace(JUDGE_OWNER,ROLE_RULE)
    try: yield
    finally: release.JUDGE_SYSTEM_PROMPTS['v4']=original


def classify(expected,verdict,error=None):
    if error: return 'execution_error'
    if verdict is None: return 'invalid_verdict'
    if expected: return 'correct_accept' if verdict else 'false_reject'
    return 'false_accept' if verdict else 'correct_reject'


async def judge(row):
    trace={};original=release.local_serving.post_async
    async def observe(*args,**kwargs):
        trace['request']=kwargs.get('json')
        response=await original(*args,**kwargs)
        trace['response']=response.json()
        return response
    start=time.monotonic();result=dict(row)
    try:
        with speaker_template(row['speaker']):
            release.local_serving.post_async=observe
            result['verdict']=await release._judge_local(row['sentence'],row['items'],deadline=time.time()+60,
                                                        question=row['question'],context=row['context'])
    except Exception as exc:
        result.update(verdict=None,error=type(exc).__name__,error_code=getattr(exc,'code',None))
    finally:
        release.local_serving.post_async=original
    result.update(seconds=round(time.monotonic()-start,3),trace=trace)
    result['classification']=classify(row['expected_accept'],result['verdict'],result.get('error'))
    return result


def summarize(rows):
    counts=Counter(r['classification'] for r in rows)
    positive=sum(r['expected_accept'] for r in rows);negative=len(rows)-positive
    valid=[r for r in rows if r['classification'] not in ('execution_error','invalid_verdict')]
    return {'n':len(rows),'positive_n':positive,'negative_n':negative,'counts':dict(counts),
            'false_accept_rate_all_negative':counts['false_accept']/negative if negative else None,
            'false_reject_rate_all_positive':counts['false_reject']/positive if positive else None,
            'unavailable_n':len(rows)-len(valid),'median_seconds':statistics.median([r['seconds'] for r in rows]) if rows else None}


def summaries(rows):
    result={'all':summarize(rows)}
    for dimension in ('family','density','split','speaker'):
        result[dimension]={v:summarize([r for r in rows if r[dimension]==v]) for v in sorted({r[dimension] for r in rows})}
    return result


def save(out,report):
    temp=out/'report.tmp';temp.write_text(json.dumps(report,indent=2)+'\n');temp.chmod(0o600);temp.replace(out/'report.json')


def render(out,report):
    esc=lambda x:html.escape(str(x))
    parts=['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">',
        '<title>TOPOS support judgment challenge</title><style>body{font:16px/1.5 system-ui;max-width:1200px;margin:32px auto;padding:20px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:15px/1.5 system-ui}article{border:1px solid #cad2db;padding:18px;margin:18px 0}table{border-collapse:collapse;width:100%}td,th{padding:9px;text-align:left;border-bottom:1px solid #ccc}.bad{color:#a12424}summary{cursor:pointer}</style>',
        '<h1>Can the support judge distinguish these claims?</h1><p>Frozen synthetic evidence; real current local judge. No final answers are generated. This is not a retrieval or permissions test. Labels were authored before model calls. Repetitions are not independent examples.</p>',
        '<p>Status: '+esc(report['status'])+'</p><pre>'+esc(json.dumps(report['summary']['all'],indent=2))+'</pre>']
    groups=defaultdict(list)
    for r in report['rows']:groups[(r['id'],r['density'])].append(r)
    for (id_,density),rows in sorted(groups.items()):
        parts.append('<article><h2>'+esc(id_+' / '+density)+'</h2><h3>'+esc(rows[0]['question'])+'</h3><details><summary>Evidence sent to the judge</summary><pre>'+esc('\n\n'.join(rows[0]['items']))+'</pre></details><table><tr><th>Claim</th><th>Expected</th><th>Actual verdicts</th></tr>')
        for claim_id in sorted({r['claim_id'] for r in rows}):
            cs=sorted([r for r in rows if r['claim_id']==claim_id],key=lambda r:r['repeat'])
            bad=any(r['classification'] in ('false_accept','false_reject','execution_error','invalid_verdict') for r in cs)
            parts.append('<tr><td>'+esc(cs[0]['sentence'])+'<p>'+esc(cs[0]['rationale'])+'</p></td><td>'+('Accept' if cs[0]['expected_accept'] else 'Reject')+'</td><td class="'+('bad' if bad else '')+'">'+esc(', '.join(r['classification'] for r in cs))+'</td></tr>')
        parts.append('</table></article>')
    parts.append('<h2>Limits</h2><ul>'+''.join('<li>'+esc(x)+'</li>' for x in report['limits'])+'</ul></html>')
    p=out/'comparison.html';p.write_text('\n'.join(parts));p.chmod(0o600)


async def run(args,catalog):
    out=Path(args.out).resolve();allowed=(ROOT/'.response-quality-artifacts').resolve()
    if allowed not in out.parents: raise ValueError('Output must be a private experiment directory')
    out.mkdir(parents=True,exist_ok=True);out.chmod(0o700)
    if (out/'report.json').exists():raise ValueError('Refusing to overwrite prior measurements')
    if release.judge_template()!='v4':raise ValueError('Expected the current v4 judge; do not silently change settings')
    sources=['topos/permissions_v2/answer_release.py','topos/permissions_v2/answer_generation.py','topos/permissions_v2/shadow_labeler_local.py']
    source_hashes={p:sha(ROOT/p) for p in sources}
    report={'schema':'support-judgment-challenge-run-1','status':'running','started_at':datetime.now(timezone.utc).isoformat(),
            'model':MODEL,'model_digest':MODEL_REVISION,'judge_template':'v4','catalog_sha256':sha(args.catalog),
            'harness_sha256':sha(__file__),'production_source_sha256':source_hashes,
            'system_prompts':{'owner':release.JUDGE_SYSTEM_PROMPTS['v4'],'assistant':release.JUDGE_SYSTEM_PROMPTS['v4'].replace(JUDGE_OWNER,ROLE_RULE)},
            'rows':[],'limits':['Synthetic claim-level diagnostic, not generated-answer quality, retrieval, owner-data validation.',
            'Owner items use the production first-person template; assistant items use an explicit synthetic speaker adapter in this process only.',
            'Cited distractors model over-citation; density effects do not measure whole-database density.',
            'Shared desktop runtime; serial calls, 60-second production maximum, no retries or model configuration changes.',
            'Three repetitions at temperature zero are reliability observations, not independent owners or calibrated population error rates.',
            'Development and held-out partitions frozen before baseline; no candidate is tuned or promoted by this run.',
            'Execution errors and invalid verdicts are separate from false rejection; no unavailable verdict earns correct rejection credit.']}
    with open('/tmp/topos-support-judgment-benchmark.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        transport=open_transport(base_url=assessment_base_url())
        try:
            await transport.verify()
            for row in rows_for(catalog):
                result=await judge(row);report['rows'].append(result);report['summary']=summaries(report['rows']);save(out,report)
                print(len(report['rows']),row['id'],row['density'],row['claim_id'],result['classification'],result['seconds'],flush=True)
            await transport.verify()
            if any(sha(ROOT/p)!=h for p,h in source_hashes.items()):raise ValueError('Production source changed during run')
            report['status']='complete_with_errors' if any(r['classification'] in ('execution_error','invalid_verdict') for r in report['rows']) else 'complete'
        except BaseException as exc:
            report.update(status='incomplete',runner_error=type(exc).__name__);raise
        finally:
            await transport.client.aclose();report['finished_at']=datetime.now(timezone.utc).isoformat();report['summary']=summaries(report['rows']);save(out,report);render(out,report)
    print(json.dumps(report['summary']['all']))


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--catalog',default=str(ROOT/'scripts/support_judgment_challenge_catalog.json'));p.add_argument('--out');p.add_argument('--validate-only',action='store_true');args=p.parse_args()
    catalog=load_catalog(args.catalog)
    if args.validate_only:print(json.dumps({'scenarios':len(catalog['scenarios']),'judgments':len(rows_for(catalog)),'model_calls':0}));return
    if not args.out:p.error('--out is required')
    asyncio.run(run(args,catalog))

if __name__=='__main__':main()
