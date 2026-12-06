"""Balance corroborated AR replacements, new candidates and original-mask fallback."""

from __future__ import annotations

import argparse
from pathlib import Path

import joblib
import numpy as np
from threadpoolctl import threadpool_limits

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate,matched_ids
from .ar_three_view_anchor import resolve
from .ar_three_view_select import as_mask,conflicts,prepare,rank
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import digest,exclusive,now,output_path


CUTS = (0.,.10,.15,.20,.25,.30,.40,.50)
FALLBACK = (.55,.70,.85,1.01)
MODES = ('replace','replace_and_add')


def apply(cases,proposed,cutoff,fallback):
    kept = [c for c in proposed if c.score>=cutoff]
    anchors = [c for c in cases if c.view==0]
    for original in anchors:
        if ((original.score>=cutoff or original.features[5]>=fallback)
                and not any(conflicts(original,c) for c in kept)):
            kept.append(original)
    unrepresented = [c.identity for c in anchors if not any(conflicts(c,k) for k in kept)]
    return kept,unrepresented


def choose_policy(hold,baseline):
    result = {}
    for mode in MODES:
        grid = []
        for cut in CUTS:
            for fallback in FALLBACK:
                matched,unmatched = 0,0
                for cases,proposed in hold:
                    final,_ = apply(cases,proposed[mode],cut,fallback)
                    hit = len({c.reference for c in final if c.reference is not None})
                    matched += hit
                    unmatched += len(final)-hit
                grid.append({'cutoff':cut,'fallback':fallback,'matched':matched,'unmatched':unmatched})
        supported = [r for r in grid if r['matched']>=baseline['matched'] and r['unmatched']<=baseline['unmatched']]
        chosen = max(supported,key=lambda r:(r['matched']-r['unmatched'],r['matched'],r['cutoff'],r['fallback'])) if supported else None
        result[mode] = {'chosen':chosen,'grid':grid}
    return result


def run(dataset,corpus,ranker,anchor,output):
    output = output_path(output,dataset)
    archive = read(corpus/'summary.json')
    score = read(ranker/'summary.json')
    prior = read(anchor/'summary.json')
    fit = read(ranker/'fit.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (archive,score,prior))
            or archive['protocol_sha256']!=digest(corpus/'protocol.json')
            or score['fit_sha256']!=digest(ranker/'fit.json')
            or fit['weight_sha256']!=digest(ranker/'ranker.joblib')
            or prior['rows_sha256']!=digest(anchor/'rows.json')
            or read(ranker/'protocol.json')['corpus_sha256']!=digest(corpus/'summary.json')
            or read(anchor/'protocol.json')['corpus_sha256']!=digest(corpus/'summary.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or any(digest(corpus/(k+'.json'))!=archive['rows_sha256'][k] for k in ('hold','development'))):
        raise ValueError('三权重训练来源或归档身份不同')
    protocol = {'code_sha256':digest(__file__),'corpus_sha256':digest(corpus/'summary.json'),
                'ranker_sha256':digest(ranker/'fit.json'),'anchor_sha256':digest(anchor/'summary.json'),
                'cutoffs':list(CUTS),'fallback':list(FALLBACK),'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('复核模型协议发生变化，另建编号')
    atomic_json(plan,protocol)
    hold = read(corpus/'hold.json')
    development = read(corpus/'development.json')
    before = totals([row['scores'][MODELS[0]] for row in hold])
    data = SegmentationDataset(dataset,'AR','validation')
    originals = {row['uri']:row for row in data.rows}
    if len(originals)!=276 or originals.keys()!={r['uri'] for r in development}:
        raise ValueError('旧开发图集合发生变化')
    reference = {r['uri']:r['arms'] for r in read(anchor/'rows.json')}
    rows = []
    with threadpool_limits(limits=4):
        model = joblib.load(ranker/'ranker.joblib')
        train_hold = []
        for row in hold:
            candidates = prepare(corpus/'hold'/row['file'],row)
            rank(candidates,model)
            train_hold.append((candidates,{m:resolve(candidates,m=='replace_and_add')[0] for m in MODES}))
        policy = choose_policy(train_hold,before)
        atomic_json(output/'fit.json',{'hold_baseline':before,'ranked_policy':policy,'score_is_uncalibrated':True})
        for i,row in enumerate(development,1):
            uri = row['uri']
            item = originals[uri]
            target = np.load(data.source(item['mask_uri']),allow_pickle=False)
            candidates = prepare(corpus/'development'/row['file'],row)
            rank(candidates,model)
            original = row['scores'][MODELS[0]]
            old = matched_ids(original)
            current = {}
            for mode in MODES:
                params = policy[mode]['chosen']
                proposed,_ = resolve(candidates,mode=='replace_and_add')
                if pair_regions(as_mask(proposed),target,'AR')!=reference[uri][mode]['score']:
                    raise ValueError('冻结的候选替换必须逐图复现')
                kept,review = (apply(candidates,proposed,params['cutoff'],params['fallback']) if params
                              else ([c for c in candidates if c.view==0],[]))
                result = pair_regions(as_mask(kept),target,'AR')
                if len(kept)!=result['candidates']:
                    raise ValueError('分配后不能合并候选')
                new = matched_ids(result)
                current[mode] = {'score':result,'gained':sorted(new-old),'lost':sorted(old-new),
                                 'anchors_for_review':review}
            rows.append({'uri':uri,'date':row['date'],'arms':current})
            if i%32==0 or i==len(development):
                atomic_json(output/'progress.json',{'state':'evaluating','evaluated':i,'total':len(development),'updated_utc':now()})
    baseline = totals([r['scores'][MODELS[0]] for r in development])
    results = {}
    for mode in MODES:
        parts = [r['arms'][mode] for r in rows]
        rating = totals([r['score'] for r in parts])
        results[mode] = {'score':rating,'passes_gate':gate(baseline,rating),'selected_policy':policy[mode]['chosen'],
                         **{key:sum(len(r[key]) for r in parts) for key in ('gained','lost','anchors_for_review')}}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','results':results,'baseline':baseline,
              'protocol_sha256':digest(plan),'fit_sha256':digest(output/'fit.json'),'rows_sha256':digest(output/'rows.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','ranker','anchor','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
