"""Measure the best disjoint grouping possible with the existing AR pixels."""
import argparse
from collections import Counter,defaultdict
from itertools import combinations
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.optimize import Bounds,LinearConstraint,milp

from .ar_fragment_residuals import overlap_table
from .ar_protected_merge import matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest,output_path


def rescue(table,limit):
    """Find maximum extra matches without touching any currently matched component."""
    baseline=table['baseline']
    taken={m['candidate'] for m in baseline['matching_regions']}
    matched=matched_ids(baseline)
    candidates=table['candidates']
    options=[]
    for j,(ref,size) in enumerate(zip(table['reference_ids'],table['reference_areas'],strict=True)):
        if ref in matched:
            continue
        pool=[i for i,c in enumerate(candidates,1) if i not in taken and c['hits'][j]]
        for n in range(2,min(limit,len(pool))+1):
            for group in combinations(pool,n):
                overlap=sum(candidates[i-1]['hits'][j] for i in group)
                area=sum(candidates[i-1]['area'] for i in group)
                if 4*overlap>=3*size and 2*overlap>=area:
                    options.append({'reference':ref,'pieces':group,'hit':overlap,'area':area})
    if not options:
        return []
    resources={k:i for i,k in enumerate(dict.fromkeys(
        [(0,a['reference']) for a in options]+[(1,i) for a in options for i in a['pieces']]))}
    matrix=np.zeros((len(resources),len(options)),dtype=np.int8)
    for j,option in enumerate(options):
        for key in [(0,option['reference'])]+[(1,i) for i in option['pieces']]:
            matrix[resources[key],j]=1
    weights=np.array([-1.-(len(x['pieces'])-1)/(1+len(candidates)) for x in options])
    result=milp(weights,integrality=np.ones(len(options)),bounds=Bounds(0,1),
                constraints=LinearConstraint(matrix,0,1))
    if not result.success:
        raise RuntimeError('参考分组最优解未核验')
    return [option for option,x in zip(options,result.x,strict=True) if x>.5]


def run(dataset,candidate,trial,output):
    version,manifest=read(candidate/'candidate.json'),read(candidate/'summary.json')
    transfer=read(trial/'summary.json')
    if (any(x['test_accessed'] for x in (version,manifest,transfer))
            or version['source_sha256']!=digest(trial/'summary.json')
            or manifest['version_sha256']!=digest(candidate/'candidate.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or manifest['rows_sha256']!=digest(candidate/'masks.json')
            or transfer['development_sha256']!=digest(trial/'development.json')):
        raise ValueError('冻结结果校验失败')
    data=SegmentationDataset(dataset,'AR','validation')
    index={r['uri']:r for r in data.rows}
    baseline={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(trial/'development.json')}
    rows=[]
    totals_by_rule=defaultdict(Counter)
    for r in read(candidate/'masks.json'):
        uri=r['uri']
        path=candidate/r['asset']
        if digest(path)!=r['mask_sha256']:
            raise ValueError('候选掩膜已改变')
        with Image.open(path) as image:
            native=np.asarray(image)
        table=overlap_table(native,np.load(data.source(index[uri]['mask_uri']),allow_pickle=False),baseline[uri])
        result={}
        for rule,limit in [('two_pieces',2),('up_to_four',4)]:
            solutions=rescue(table,limit)
            result[rule]=solutions
            totals_by_rule[rule].update({'recovered':len(solutions),
                'unmatched_removed':sum(len(s['pieces']) for s in solutions)})
        rows.append({'uri':uri,'rules':result})
    if len(rows)!=276 or {r['uri'] for r in rows}!=set(index):
        raise ValueError('固定开发图未全部核验')
    original=totals(list(baseline.values()))
    atomic_json(output/'rows.json',rows)
    report={'state':'completed','baseline':original,'rules':dict(totals_by_rule),
            'scope':'Uses references for an optimistic diagnostic. Only groups recovering a missed instance; no additions, pruning or splits.',
            'code_sha256':digest(__file__),'rows_sha256':digest(output/'rows.json'),
            'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','trial','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
