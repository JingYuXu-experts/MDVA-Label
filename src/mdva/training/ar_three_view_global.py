"""Test global region selection and measure the ceiling of frozen candidate shapes."""

from __future__ import annotations

import argparse
from collections import Counter
from functools import lru_cache
from pathlib import Path

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate, matched_ids
from .ar_three_view_anchor import resolve
from .ar_three_view_select import as_mask, conflicts, prepare, rank
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, exclusive, now, output_path


CUTS = (.05,.10,.15,.20,.25,.30,.40,.50)
ANCHOR_BONUSES = (0.,.05,.10,.20)


def graph(candidates):
    edges = [0]*len(candidates)
    for i,left in enumerate(candidates):
        for j in range(i+1,len(candidates)):
            if conflicts(left,candidates[j]):
                edges[i] |= 1<<j
                edges[j] |= 1<<i
    return edges


def optimum(edges, weights):
    """Solve only mutually incompatible components; isolated candidates are trivial."""
    positive = sum(1<<i for i,w in enumerate(weights) if w>0)

    @lru_cache(maxsize=None)
    def solve(active):
        if not active:
            return 0,0
        root = active & -active
        cluster = root
        frontier = root
        while frontier:
            one = frontier & -frontier
            frontier ^= one
            adjacent = edges[one.bit_length()-1]&active&~cluster
            cluster |= adjacent
            frontier |= adjacent
        if cluster!=active:
            a,b = solve(cluster),solve(active^cluster)
            return a[0]+b[0],a[1]|b[1]
        nodes = [i for i in range(len(edges)) if active&(1<<i)]
        vertex = max(nodes,key=lambda i:((active&edges[i]).bit_count(),weights[i],-i))
        rest = active^(1<<vertex)
        a,b = solve(rest),solve(rest&~edges[vertex])
        used = weights[vertex]+b[0],b[1]|(1<<vertex)
        return used if used[0]>a[0] else a

    _,mask = solve(positive)
    return [i for i in range(len(edges)) if mask&(1<<i)]


def selection(cases, edges, cutoff, bonus):
    # All ranking scores come from the original fit partition, never from reference IDs here.
    weights = [round(100000*(c.score-cutoff+(bonus if c.view==0 else 0)))
               if c.score>=cutoff else 0 for c in cases]
    return [cases[i] for i in optimum(edges,weights)]


def hold_policy(corpus, rows, model):
    groups = []
    for row in rows:
        cases = prepare(corpus/'hold'/row['file'],row)
        rank(cases,model)
        groups.append((cases,graph(cases)))
    control = totals([r['scores'][MODELS[0]] for r in rows])
    results = []
    for cutoff in CUTS:
        for bonus in ANCHOR_BONUSES:
            matched,proposed = 0,0
            for cases,edges in groups:
                chosen = selection(cases,edges,cutoff,bonus)
                matched += len({c.reference for c in chosen if c.reference is not None})
                proposed += len(chosen)
            results.append({'cutoff':cutoff,'bonus':bonus,'matched':matched,'unmatched':proposed-matched})
    admissible = [r for r in results if r['matched']>=control['matched'] and r['unmatched']<=control['unmatched']]
    best = max(admissible,key=lambda row:(row['matched']-row['unmatched'],row['matched'],row['cutoff'])) if admissible else None
    return {'selected':best,'control':control,'grid':results}


def missed_kind(area, cover, single, same):
    if not cover:
        return 'no_pixel_overlap'
    if 4*cover<3*area:
        return 'pooled_coverage_under_75'
    if single:
        return 'individual_match_exists'
    if 4*same<3*area:
        return 'only_pooled_views_cover_75'
    return 'fragmented_or_candidate_excess'


def errors(ref,cases,score):
    found = matched_ids(score)
    variants = [as_mask([c for c in cases if c.view==view]) for view in range(3)]
    union = np.logical_or.reduce(variants)
    rows = []
    for identity,area in zip(*np.unique(ref,return_counts=True),strict=True):
        if not identity or identity in found:
            continue
        mask = ref==identity
        count = int(np.count_nonzero(mask&union))
        each = max(int(np.count_nonzero(mask&v)) for v in variants)
        rows.append({'reference':int(identity),'area':int(area),'pooled_pixels':count,'best_view_pixels':each,
                     'reason':missed_kind(int(area),count,any(c.reference==identity for c in cases),each)})
    return rows


def run(dataset,corpus,ranker,anchor,output):
    output = output_path(output,dataset)
    archive,learner,replay = (read(p/'summary.json') for p in (corpus,ranker,anchor))
    fit = read(ranker/'fit.json')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (archive,learner,replay))
            or archive['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(ranker/'protocol.json')['corpus_sha256']!=digest(corpus/'summary.json')
            or read(anchor/'protocol.json')['corpus_sha256']!=digest(corpus/'summary.json')
            or learner['fit_sha256']!=digest(ranker/'fit.json') or fit['weight_sha256']!=digest(ranker/'ranker.joblib')
            or replay['rows_sha256']!=digest(anchor/'rows.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or any(digest(corpus/(k+'.json'))!=archive['rows_sha256'][k] for k in ('hold','development'))):
        raise ValueError('旧开发与训练对照来源身份不符')
    lock = {'code_sha256':digest(__file__),'corpus_sha256':digest(corpus/'summary.json'),
            'ranker_sha256':digest(ranker/'fit.json'),'anchor_sha256':digest(anchor/'summary.json'),
            'cutoff_grid':list(CUTS),'anchor_bonus':list(ANCHOR_BONUSES),
            'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=lock:
        raise ValueError('全局候选协议有变化，使用新的实验编号')
    atomic_json(plan,lock)
    data = SegmentationDataset(dataset,'AR','validation')
    originals = {r['uri']:r for r in data.rows}
    previous = {r['uri']:r['arms']['replace_and_add']['score'] for r in read(anchor/'rows.json')}
    development = read(corpus/'development.json')
    if len(data)!=276 or originals.keys()!=previous.keys() or originals.keys()!={r['uri'] for r in development}:
        raise ValueError('只能使用原批次开发集')
    with threadpool_limits(limits=4):
        model = joblib.load(ranker/'ranker.joblib')
        policy = hold_policy(corpus,read(corpus/'hold.json'),model)
        atomic_json(output/'fit.json',policy)
        chosen = policy['selected']
        rows = []
        for i,item in enumerate(development,1):
            uri = item['uri']
            cases = prepare(corpus/'development'/item['file'],item)
            ref = np.load(data.source(originals[uri]['mask_uri']),allow_pickle=False)
            base = item['scores'][MODELS[0]]
            old = matched_ids(base)
            ancestry,_ = resolve(cases,True)
            historical = pair_regions(as_mask(ancestry),ref,'AR')
            if historical!=previous[uri]:
                raise ValueError('必须复现已有三权重候选')
            edges = graph(cases)
            rank(cases,model)
            selected = selection(cases,edges,chosen['cutoff'],chosen['bonus']) if chosen else [c for c in cases if c.view==0]
            candidate = pair_regions(as_mask(selected),ref,'AR')
            if candidate['candidates']!=len(selected):
                raise ValueError('全局选择不能把相邻区域合并')
            oracle_weight = [int(c.reference is not None) for c in cases]
            keep_weight = [len(cases)+1 if c.reference in old else int(c.reference is not None) for c in cases]
            oracle = [cases[k] for k in optimum(edges,oracle_weight)]
            preserve = [cases[k] for k in optimum(edges,keep_weight)]
            oracle_match,preserve_match = (pair_regions(as_mask(v),ref,'AR') for v in (oracle,preserve))
            if not old<=matched_ids(preserve_match):
                raise ValueError('诊断中的原始正确候选必须全部保留')
            new = matched_ids(candidate)
            rows.append({'uri':uri,'date':item['date'],'score':candidate,'gained':sorted(new-old),'lost':sorted(old-new),
                         'oracle_matches':oracle_match['matched'],'oracle_preserving_matches':preserve_match['matched'],
                         'oracle_source_counts':dict(Counter(MODELS[c.view] for c in oracle)),
                         'unmatched_from_anchored_replay':errors(ref,cases,historical)})
            if i%32==0 or i==len(data):
                atomic_json(output/'progress.json',{'state':'evaluating','evaluated':i,'total':len(data),'updated_utc':now()})
    control = totals([r['scores'][MODELS[0]] for r in development])
    result = totals([r['score'] for r in rows])
    atomic_json(output/'rows.json',rows)
    status = {'state':'completed','baseline':control,'global_selection':result,'passes_gate':gate(control,result),
              'gained':sum(len(r['gained']) for r in rows),'lost':sum(len(r['lost']) for r in rows),'held_policy':chosen,
              'oracle_matches':sum(r['oracle_matches'] for r in rows),
              'oracle_preserving_matches':sum(r['oracle_preserving_matches'] for r in rows),
              'oracle_scope':'Maximum frozen previously assigned matches under no mask contacts; annotations only for diagnosis.',
              'remaining_error_types':dict(Counter(v['reason'] for r in rows for v in r['unmatched_from_anchored_replay'])),
              'protocol_sha256':digest(plan),'rows_sha256':digest(output/'rows.json'),'fit_sha256':digest(output/'fit.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',status)
    return status


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','ranker','anchor','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    with exclusive(output_path(args.output,args.dataset)/'study.lock'):
        print(run(**vars(args)),flush=True)
