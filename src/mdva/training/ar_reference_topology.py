"""Measure the representational loss of perfect foreground followed by AR component extraction."""
import argparse
from collections import Counter,defaultdict
from pathlib import Path

import numpy as np
from scipy.ndimage import find_objects,label

from .ar_protected_merge import matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import digest,output_path


def reference_geometry(ref):
    score=pair_regions(ref>0,ref,'AR')
    assigned=matched_ids(score)
    rows=[]
    for idx,box in enumerate(find_objects(ref.astype(np.int32)),1):
        if box is None:
            continue
        sub,n=label(ref[box]==idx)
        area=np.bincount(sub.ravel(),minlength=n+1)[1:]
        rows.append({'reference':idx,'area':int(area.sum()),'components':n,
                     'largest_fraction':float(area.max()/area.sum()),'perfect_foreground_match':idx in assigned})
    return score,rows


def run(dataset,stability,output):
    report=read(stability/'summary.json')
    if report['test_accessed'] or digest(stability/'per-reference.json')!=report['per_reference_sha256']:
        raise ValueError('三种子开发记录身份不同')
    known={(r['uri'],r['reference']):r for r in read(stability/'per-reference.json')}
    grouped=defaultdict(Counter)
    scores=[]
    records=[]
    data=SegmentationDataset(dataset,'AR','validation')
    for row in data.rows:
        ref=np.load(data.source(row['mask_uri']),allow_pickle=False)
        oracle,items=reference_geometry(ref)
        scores.append(oracle)
        for item in items:
            evidence=known[(row['uri'],item['reference'])]
            state='missed_all_seeds' if not evidence['matched_seeds'] else 'found_one_or_more'
            if item['area']!=evidence['area']:
                raise ValueError('实例像素数不一致')
            for group in ('all',state):
                grouped[group].update({'total':1,'multi_piece':int(item['components']>1),
                                       'largest_under_75':int(item['largest_fraction']<.75),
                                       'perfect_foreground_unmatched':int(not item['perfect_foreground_match'])})
            records.append({'uri':row['uri'],**item,'matched_seeds':evidence['matched_seeds']})
    if len(records)!=len(known):
        raise ValueError('开发图与已核验区域数不一致')
    atomic_json(output/'rows.json',records)
    result={'state':'completed','perfect_foreground':totals(scores),'groups':dict(grouped),
            'data_sha256':digest(dataset/'manifest-hashes.json'),'rows_sha256':digest(output/'rows.json'),
            'scope':'Reference-only thought experiment. A predicted bridge can change matching; not a limit on every prediction.',
            'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','stability','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
