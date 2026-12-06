"""Keep s42 as the default and test corroborated region replacements."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate,matched_ids
from .ar_three_view_select import as_mask,conflicts,overlap,prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import digest,exclusive,now,output_path


ARMS = ('replace','replace_and_add')
PAIR_IOU = .45
ANCHOR_RETENTION = .80
MAX_AREA_RATIO = 3.


def proposals(cases):
    """Mutual best shape match in the two independent alternative weights."""
    first = [p for p in cases if p.view==1]
    second = [p for p in cases if p.view==2]
    matrix = np.zeros((len(first),len(second)))
    for i,a in enumerate(first):
        for j,b in enumerate(second):
            common = overlap(a,b)
            matrix[i,j] = common/(a.area+b.area-common)
    if not matrix.size:
        return []
    columns,rows = matrix.argmax(axis=1),matrix.argmax(axis=0)
    return [(float(matrix[i,j]),first[i],second[j]) for i,j in enumerate(columns)
            if rows[j]==i and matrix[i,j]>=PAIR_IOU]


def resolve(cases,allow_add):
    anchors = [c for c in cases if c.view==0]
    accepted = anchors.copy()
    replaced = set()
    actions = Counter()
    for _,left,right in sorted(proposals(cases),key=lambda p:-p[0]):
        a = [p for p in anchors if conflicts(p,left)]
        b = [p for p in anchors if conflicts(p,right)]
        if [p.identity for p in a]!=[p.identity for p in b] or len(a)>1:
            actions['different_or_multiple_anchors'] += 1
            continue
        if not a and not allow_add:
            actions['unattached_for_review'] += 1
            continue
        seed = a[0] if a else None
        if seed and seed.identity in replaced:
            actions['competing_replacement'] += 1
            continue
        options = []
        for p in (left,right):
            if seed and (overlap(p,seed)<ANCHOR_RETENTION*seed.area or p.area>MAX_AREA_RATIO*seed.area):
                continue
            if not any(conflicts(p,c) for c in accepted if c is not seed):
                options.append(p)
        if not options:
            actions['kept_anchor_or_overlap_rejected'] += 1
            continue
        chosen = max(options,key=lambda r:(r.features[4],r.features[5],-r.view))
        if seed:
            accepted = [p for p in accepted if p is not seed]
            replaced.add(seed.identity)
        accepted.append(chosen)
        actions['replaced' if seed else 'independent_added'] += 1
    return accepted,dict(actions)


def accessible(cases,base_ids):
    """Audit upper bounds using reference matches, separate from real selection."""
    anchors = [p for p in cases if p.view==0 and p.reference is not None]
    attainable = set()
    selected_by_both = set()
    for _,a,b in proposals(cases):
        if a.reference is not None and a.reference==b.reference and a.reference not in base_ids:
            selected_by_both.add(a.reference)
            if any(not any(conflicts(p,anchor) for anchor in anchors) for p in (a,b)):
                attainable.add(a.reference)
    return sorted(selected_by_both),sorted(attainable)


def run(dataset,corpus,output):
    output = output_path(output,dataset)
    summary,plan = (read(corpus/name) for name in ('summary.json','protocol.json'))
    if (summary['state']!='completed' or summary['test_accessed']
            or summary['protocol_sha256']!=digest(corpus/'protocol.json')
            or summary['rows_sha256']['development']!=digest(corpus/'development.json')
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('冻结开发候选的来源身份不符')
    records = read(corpus/'development.json')
    data = SegmentationDataset(dataset,'AR','validation')
    items = {r['uri']:r for r in data.rows}
    if len(items)!=276 or items.keys()!={r['uri'] for r in records}:
        raise ValueError('只核对原来的276张开发图')
    protocol = {'code_sha256':digest(__file__),'geometry_code_sha256':digest(Path(__file__).with_name('ar_three_view_select.py')),
                'corpus_sha256':digest(corpus/'summary.json'),'pair_iou':PAIR_IOU,'anchor_retention':ANCHOR_RETENTION,
                'maximum_anchor_area_ratio':MAX_AREA_RATIO,'arms':list(ARMS),'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('规则变化使用新实验')
    atomic_json(path,protocol)
    rows = []
    for i,record in enumerate(records,1):
        uri = record['uri']
        data_row = items[uri]
        ref = np.load(data.source(data_row['mask_uri']),allow_pickle=False)
        cases = prepare(corpus/'development'/record['file'],record)
        before = record['scores'][MODELS[0]]
        known = matched_ids(before)
        paired,unblocked = accessible(cases,known)
        outcomes = {}
        for arm in ARMS:
            chosen,actions = resolve(cases,arm=='replace_and_add')
            score = pair_regions(as_mask(chosen),ref,'AR')
            if score['candidates']!=len(chosen):
                raise ValueError('替换候选出现重叠或错并')
            found = matched_ids(score)
            outcomes[arm] = {'score':score,'gained':sorted(found-known),'lost':sorted(known-found),'actions':actions}
        rows.append({'uri':uri,'date':record['date'],'arms':outcomes,'paired_oracle':paired,'unblocked_oracle':unblocked})
        if i%32==0 or i==len(records):
            atomic_json(output/'progress.json',{'state':'evaluating','evaluated':i,'total':len(records),'updated_utc':now()})
    control = totals([r['scores'][MODELS[0]] for r in records])
    results = {}
    for arm in ARMS:
        values = [r['arms'][arm] for r in rows]
        score = totals([v['score'] for v in values])
        actions = Counter()
        for v in values:
            actions.update(v['actions'])
        results[arm] = {'score':score,'gained':sum(len(v['gained']) for v in values),
                        'lost':sum(len(v['lost']) for v in values),'actions':dict(actions),
                        'passes_gate':gate(control,score)}
    atomic_json(output/'rows.json',rows)
    summary = {'state':'completed','baseline':control,'results':results,
               'corroborated_oracle':sum(len(r['paired_oracle']) for r in rows),
               'unblocked_corroborated_oracle':sum(len(r['unblocked_oracle']) for r in rows),
               'oracle_scope':'Reference masks only diagnose unrealized matches; neither reported quantity is a deployed score.',
               'protocol_sha256':digest(path),'rows_sha256':digest(output/'rows.json'),
               'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
