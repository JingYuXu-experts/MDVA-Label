"""Summarize paired region differences for the completed AR sample-size study."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np

from .ar_protected_merge import matched_ids
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest, now


ARMS = ('25','50','100')
SUMMARY_COLUMNS = ('matched','candidates','references')


def paired(before, after):
    first = {r['uri']:r for r in before}
    second = {r['uri']:r for r in after}
    if len(first)!=276 or first.keys()!=second.keys():
        raise ValueError('区域比较须使用同一开发图')
    blocks = defaultdict(lambda: np.zeros((2,3), dtype=np.int64))
    diff = []
    for uri in sorted(first):
        a,b = first[uri],second[uri]
        if a['date']!=b['date'] or a['score']['references']!=b['score']['references']:
            raise ValueError('验证图时间或参考数量改变')
        sa,sb = a['score'],b['score']
        original,new = matched_ids(sa),matched_ids(sb)
        blocks[date.fromisoformat(a['date']).toordinal()//27] += [[s[k] for k in SUMMARY_COLUMNS] for s in (sa,sb)]
        diff.append({'uri':uri,'date':a['date'],'gained':sorted(new-original),'lost':sorted(original-new),
                     'unmatched_delta':sb['unmatched']-sa['unmatched']})
    values = np.stack([blocks[k] for k in sorted(blocks)])
    rng = np.random.default_rng(2026)
    choices = rng.integers(0,len(values),size=(2000,len(values)))
    draws = values[choices].sum(axis=1)
    columns = {'precision_delta':(draws[:,:,0]/np.maximum(draws[:,:,1],1)),
               'recall_delta':(draws[:,:,0]/np.maximum(draws[:,:,2],1)),
               'missed_delta':draws[:,:,2]-draws[:,:,0],
               'unmatched_delta':draws[:,:,1]-draws[:,:,0]}
    bounds = {k:np.percentile(v[:,1]-v[:,0],(2.5,97.5)).tolist() for k,v in columns.items()}
    return {'time_blocks':len(blocks),'bootstrap_95_intervals':bounds,'images':diff,
            'gained':sum(len(d['gained']) for d in diff),'lost':sum(len(d['lost']) for d in diff)}


def run(study):
    snapshot = read(study/'summary.json',{})
    protocol = study/'training-protocol.json'
    groups = read(study/'cohorts.json')
    if (snapshot.get('state')!='completed' or snapshot.get('test_accessed') or
            read(protocol)['cohorts_sha256']!=digest(study/'cohorts.json')):
        raise ValueError('样本量实验与开发评价须完整，使用冻结分组')
    records, metrics = {}, {}
    for arm in ARMS:
        base = study/f'cohort-{arm}'
        report = read(base/'development.json')
        if (report['test_accessed'] or report['protocol_sha256']!=digest(protocol) or
                report['checkpoint_sha256']!=digest(base/'last.pt') or
                report['rows_sha256']!=digest(base/'development-rows.json')):
            raise ValueError('样本量实验权重或评分身份不符')
        records[arm] = read(base/'development-rows.json')
        score = totals([r['score'] for r in records[arm]])
        if score!=report['score']:
            raise ValueError('逐图计数不能复算总分')
        metrics[arm] = {'sample_inventory':groups['summary'][arm],'score':score,'strata':report['strata'],
                        'rows_sha256':report['rows_sha256'],'actual_updates':report['successful_optimizer_updates']}
    comparisons = {f'{a}_to_{b}':paired(records[a],records[b]) for a,b in zip(ARMS[:-1],ARMS[1:],strict=True)}
    common = len({m['actual_updates'] for m in metrics.values()})==1
    counts = [m['score'] for m in metrics.values()]
    improving = all(b['unmatched_references']<a['unmatched_references'] and b['unmatched']<=a['unmatched']
                    for a,b in zip(counts[:-1],counts[1:],strict=True))
    result = {'state':'completed','updated_utc':now(),'metrics':metrics,'comparisons':comparisons,
              'same_successful_update_count':common,'consistent_paired_improvement_in_both_steps':improving,
              'limitations':['One seed; paired resampling reflects development dates and does not capture training seed variation.',
                 groups['warning'],'Intervals do not establish the causal effect of adding images independently of date mix.'],
              'protocol_sha256':digest(protocol),'test_accessed':False}
    atomic_json(study/'paired-comparison.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study',required=True,type=Path)
    args = parser.parse_args()
    run(args.study)
