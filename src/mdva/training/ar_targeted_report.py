"""Evaluate whether AR enrichment improves the exact regions it was designed to find."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import numpy as np
from scipy.ndimage import find_objects

from .ar_hmi_registration import DISPLAY_RADIUS
from .ar_protected_merge import matched_ids
from .ar_targeted_training import ARMS, validate_result
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def subgroups(ref, identity, bounds, count, tags):
    y,x = bounds
    yy,xx = np.nonzero(ref[bounds]==identity)
    if len(yy)!=count:
        raise ValueError('已冻结的实例像素面积不一致')
    cy,cx = y.start+float(yy.mean()),x.start+float(xx.mean())
    radius = np.hypot(cx-(ref.shape[1]-1)/2,cy-(ref.shape[0]-1)/2)/DISPLAY_RADIUS
    groups = ['all']
    if count<256:
        groups.append('small')
    if radius>=.90:
        groups.append('near_limb')
        if count<256:
            groups.append('small_near_limb')
    return groups+tags


def paired_intervals(blocks):
    pairs = np.array(list(blocks.values()),dtype=np.int32)
    draws = np.random.default_rng(2026).integers(len(pairs),size=(2000,len(pairs)))
    totals = pairs[draws].sum(axis=1)
    changes = totals[:,1]/totals[:,0]
    return {'paired_blocks':len(pairs),'repetitions':2000,
            'recall_difference_95pct':np.percentile(changes,[2.5,97.5]).tolist()}


def run(dataset, study, coverage, output):
    report,known = read(study/'summary.json'),read(coverage/'summary.json')
    if (report['test_accessed'] or known['test_accessed'] or report['state']!='completed'
            or report['protocol_sha256']!=digest(study/'protocol.json')
            or read(study/'protocol.json')['coverage_sha256']!=digest(coverage/'summary.json')
            or known['misses_sha256']!=digest(coverage/'misses.json')
            or read(coverage/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只评价已完成且同身份的开发对照')
    scores = {}
    for arm in ARMS:
        folder = study/arm
        validate_result(folder,report['results'][arm]['development'])
        scores[arm] = {r['uri']:r for r in read(folder/'development-rows.json')}
    old_misses = {(image['uri'],r['id']):r for image in read(coverage/'misses.json') for r in image['regions']}
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or any(v.keys()!={x['uri'] for x in data.rows} for v in scores.values()):
        raise ValueError('配对开发图集合不同')
    groups = defaultdict(Counter)
    blocks = defaultdict(lambda:[0,0])
    examples = []
    for item in data.rows:
        uri = item['uri']
        control,targeted = (matched_ids(scores[arm][uri]['score']) for arm in ARMS)
        counts = item['mask_statistics']['pixels']
        ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
        for identity,bounds in enumerate(find_objects(ref,max_label=max(map(int,counts))),1):
            if bounds is None:
                continue
            row = old_misses.get((uri,identity),{})
            tags = ['prior_complete_misses'] if row else []
            if row.get('state')=='measured' and row['absolute_p95_gauss']<=200.:
                tags.append('weak_measured_prior_misses')
            count = counts[str(identity)]
            categories = subgroups(ref,identity,bounds,count,tags)
            baseline,new = identity in control,identity in targeted
            for name in categories:
                groups[name].update({'references':1,'control_found':int(baseline),'targeted_found':int(new),
                                     'gained':int(new and not baseline),'lost':int(baseline and not new)})
            block = blocks[date.fromisoformat(item['date']).toordinal()//27]
            block[0] += 1
            block[1] += int(new)-int(baseline)
            if row or baseline!=new:
                examples.append({'uri':uri,'date':item['date'],'id':identity,'groups':categories,'area':count,
                                 'baseline':baseline,'targeted':new,'case_id':row.get('case_id')})
    if groups['prior_complete_misses']['references']!=24:
        raise ValueError('全部漏检参考未评价')
    atomic_json(output/'cases.json',examples)
    summary = {'state':'completed','study_sha256':digest(study/'summary.json'),
               'groups':dict(groups),'statistics':paired_intervals(blocks),'test_accessed':False,
               'group_centroid_basis':'reference pixel centroid, the same rule as training coverage',
               'cases_sha256':digest(output/'cases.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','study','coverage','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
