"""Summarize paired AR recall and candidate burden for sampling and loss trials."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import numpy as np

from .ar_protected_merge import matched_ids
from .ar_targeted_training import validate_result
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def paired_metrics(images, left, right):
    blocks = defaultdict(lambda:np.zeros(6,dtype=np.int32))
    groups = defaultdict(Counter)
    for item in images:
        a,b = left[item['uri']],right[item['uri']]
        k = date.fromisoformat(item['date']).toordinal()//27
        blocks[k] += [a['matched'],b['matched'],a['candidates'],b['candidates'],a['references'],1]
        hits1,hits2 = matched_ids(a),matched_ids(b)
        for k,area in item['mask_statistics']['pixels'].items():
            if int(k)<=0:
                continue
            region = int(k)
            subgroup = 'under256' if area<256 else '256to1023' if area<1024 else '1024plus'
            for name in ('all',subgroup):
                groups[name].update({'reference':1,'control_matched':int(region in hits1),
                                     'candidate_matched':int(region in hits2),
                                     'gained':int(region not in hits1 and region in hits2),
                                     'lost':int(region in hits1 and region not in hits2)})
    raw = np.stack(list(blocks.values()))
    choices = np.random.default_rng(2026).integers(len(raw),size=(2000,len(raw)))
    combined = raw[choices].sum(axis=1)
    control,new,nc,nn,refs,frames = combined.T
    changes = {'recall':(new-control)/refs,
               'precision':new/nn-control/nc,
               'extras_per100images':100*((nn-new)-(nc-control))/frames}
    return {'groups':dict(groups),'blocks':len(raw),'repetitions':len(choices),
            'percentile_95':{k:np.percentile(v,[2.5,97.5]).tolist() for k,v in changes.items()}}


def run(dataset, phase, training, output):
    original = read(phase/'summary.json')
    revised = read(training/'summary.json')
    if (any(r['state']!='completed' or r['test_accessed'] for r in (original,revised))
            or original['parts']['development']['rows_sha256']!=digest(phase/'development.json')
            or revised['protocol_sha256']!=digest(training/'protocol.json')):
        raise ValueError('只能比较封存的开发结果')
    data = SegmentationDataset(dataset,'AR','validation')
    old_rows = read(phase/'development.json')
    base = {r['uri']:r['baseline'] for r in old_rows}
    refs = {r['uri'] for r in data.rows}
    if refs!=base.keys() or len(refs)!=276:
        raise ValueError('必须使用相同开发图')
    scored = {}
    for name in original['parts']['development']['arms']:
        arm = {r['uri']:r['arms'][name]['score'] for r in old_rows}
        scored['phase_'+name] = paired_metrics(data.rows,base,arm)
    controls = {}
    for name in ('pixel_boundary','instance_coverage'):
        folder = training/name
        validate_result(folder,revised['results'][name]['development'])
        controls[name] = {r['uri']:r['score'] for r in read(folder/'development-rows.json')}
        if controls[name].keys()!=refs:
            raise ValueError('开发结果范围不同')
    scored['instance_coverage_vs_control'] = paired_metrics(data.rows,controls['pixel_boundary'],controls['instance_coverage'])
    scored['instance_coverage_vs_original'] = paired_metrics(data.rows,base,controls['instance_coverage'])
    result = {'state':'completed','results':scored,'phase_sha256':digest(phase/'summary.json'),
              'training_sha256':digest(training/'summary.json'),
              'scope':'Descriptive paired development comparison, not blind validation or multiple-hypothesis inference.',
              'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','phase','training','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
