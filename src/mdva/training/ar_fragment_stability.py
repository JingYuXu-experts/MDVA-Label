"""Measure same-image reproducibility of the frozen AR fragment rule."""
import argparse
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import numpy as np
from scipy.ndimage import find_objects

from .ar_protected_merge import matched_ids
from .ar_targeted_report import subgroups
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, output_path, now


def intervals(rows):
    """Paired 27-day block bootstrap with a common sample across models."""
    blocks = defaultdict(lambda:np.zeros(6,dtype=np.int64))
    for day,before,after in rows:
        block = blocks[date.fromisoformat(day).toordinal()//27]
        block += [before['references'],before['candidates'],before['matched'],
                  after['candidates'],after['matched'],before['unmatched']]
    arr = np.array(list(blocks.values()))
    indices = np.random.default_rng(2026).integers(len(arr),size=(2000,len(arr)))
    n,p0,t0,p1,t1,extra = arr[indices].sum(axis=1).T
    if np.any(np.minimum.reduce((n,p0,p1,extra))<=0):
        raise ValueError('有区间抽样没有分母')
    return {'blocks':len(blocks),'draws':len(indices),'seed':2026,
            'precision_delta_95':np.percentile(t1/p1-t0/p0,[2.5,97.5]).tolist(),
            'recall_delta_95':np.percentile((t1-t0)/n,[2.5,97.5]).tolist(),
            'unmatched_fraction_removed_95':np.percentile(1-(p1-t1)/extra,[2.5,97.5]).tolist()}


def run(dataset,trial,replications,audit,output):
    initial = read(trial/'summary.json')
    final = read(replications/'summary.json')
    problem = read(audit/'summary.json')
    if (any(r['state']!='completed' or r['test_accessed'] for r in (initial,final,problem))
            or initial['development_sha256']!=digest(trial/'development.json')
            or read(trial/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or read(replications/'protocol.json')['transfer_sha256']!=digest(trial/'summary.json')
            or final['protocol_sha256']!=digest(replications/'protocol.json')
            or problem['rows_sha256']!=digest(audit/'rows.json')):
        raise ValueError('需要已冻结、同一批开发资料的三种子正式复算记录')
    problems = {(r['uri'],m['reference']):m['category'] for r in read(audit/'rows.json') for m in r['misses']}
    all_runs = {'17':{r['uri']:(r['baseline'],r['arms']['with_short_fallback']['score']) for r in read(trial/'development.json')}}
    for seed in ('42','2026'):
        file = replications/f's{seed}/development.json'
        if final['results'][seed]['rows_sha256']!=digest(file):
            raise ValueError('复验逐图记录改变')
        all_runs[seed] = {r['uri']:(r['baseline'],r['result']['score']) for r in read(file)}
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data.rows)!=276 or any(set(index)!={r['uri'] for r in data.rows} for index in all_runs.values()):
        raise ValueError('三种子的开发图不同')
    history = []
    groups = defaultdict(Counter)
    misses = Counter()
    for row in data.rows:
        uri = row['uri']
        ref = np.load(data.source(row['mask_uri']),allow_pickle=False)
        bounds = find_objects(ref.astype(np.int32))
        ids,counts = np.unique(ref[ref>0],return_counts=True)
        found = {seed:matched_ids(index[uri][1]) for seed,index in all_runs.items()}
        for identifier,count in zip(ids.tolist(),counts.tolist(),strict=True):
            which = [seed for seed,hits in found.items() if identifier in hits]
            member = subgroups(ref,identifier,bounds[identifier-1],count,[])
            if len(ids)>1:
                member.append('multi_reference_image')
            state = ('never_matched','one_seed','two_seeds','every_seed')[len(which)]
            for group in member:
                groups[group][state]+=1
            cause = problems.get((uri,identifier),'matched_before_first_seed_join')
            if not which:
                misses[cause]+=1
            history.append({'uri':uri,'date':row['date'],'reference':identifier,'area':count,
                            'groups':member,'matched_seeds':which,'original_seed17_condition':cause})
    if len(history)!=762:
        raise ValueError('参考区域清单不完整')
    stats = {seed:intervals([(row['date'],*index[row['uri']]) for row in data.rows]) for seed,index in all_runs.items()}
    report = {'state':'completed','groups':dict(groups),'unresolved_by_seed17_original_condition':dict(misses),
              'paired_intervals':stats,'test_accessed':False,'deployed':False,'updated_utc':now(),
              'sources':{p.parent.name:digest(p) for p in (p/'summary.json' for p in (trial,replications,audit))}}
    atomic_json(output/'per-reference.json',history)
    report['per_reference_sha256'] = digest(output/'per-reference.json')
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','trial','replications','audit','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
