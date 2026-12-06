"""Separate center detection, ellipse geometry and insertion constraints on old development data."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from scipy.ndimage import binary_dilation, find_objects
import torch

from .ar_instance_center import Detector, FIXED_SCORE, ROOT, ellipse, evaluate, result
from .ar_three_view_select import as_mask, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


DIAGNOSTIC_SCORES = (.25, .35, FIXED_SCORE)
IDEAL_ELLIPSE_SCALES = (1., 1.125)


def instance_geometry(reference):
    identities, inverse, counts = np.unique(reference, return_inverse=True, return_counts=True)
    bounds = find_objects(inverse.reshape(reference.shape)+1)
    return [(int(identity), int(area), (x.start,y.start,x.stop,y.stop))
            for identity,area,(y,x) in zip(identities,counts,bounds,strict=True) if identity]


def geometry_check(reference, identity, area, predicted):
    if predicted is None:
        return False
    bounds, mask = predicted
    overlap = int(np.count_nonzero(mask & (reference[bounds]==identity)))
    return 4*overlap>=3*area and 2*overlap>=int(mask.sum())


def collect_geometry(reference, old, earlier_errors, shapes, center_proposals):
    blocked = binary_dilation(as_mask([shape for shape in shapes if shape.view==0]))
    observations = []
    for identity,area,(x0,y0,x1,y1) in instance_geometry(reference):
        center = (x0+x1)/2,(y0+y1)/2
        width,height = x1-x0,y1-y0
        ideal = [ellipse(*center,width*scale,height*scale) for scale in IDEAL_ELLIPSE_SCALES]
        viable = [shape for shape in ideal if geometry_check(reference,identity,area,shape)]
        learned = [row for row in center_proposals if abs(row['ellipse'][0]-center[0])<=width/4
                   and abs(row['ellipse'][1]-center[1])<=height/4]
        observations.append({'reference':identity,'area':area,'bbox_xyxy':[x0,y0,x1,y1],
            's42_matched':identity in old,'three_weight_miss':earlier_errors.get(identity),
            'perfect_box_passes_purity':2*area>=width*height,'perfect_ellipse_passes_both':bool(viable),
            'perfect_ellipse_disconnected_from_s42':any(not np.any(blocked[bounds]&mask) for bounds,mask in viable),
            'center_at_half_in_central_box':bool(learned),
            'center_at_half_and_extent_pass':any(geometry_check(reference,identity,area,ellipse(*row['ellipse'])) for row in learned)})
    return observations


def run(dataset,corpus,global_review,pilot,output):
    configure_environment()
    arch,old,detector = (read(path/'summary.json') for path in (corpus,global_review,pilot))
    if (any(a['test_accessed'] or a['state']!='completed' for a in (arch,old,detector))
            or arch['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or digest(corpus/'development.json')!=arch['rows_sha256']['development']
            or old['rows_sha256']!=digest(global_review/'rows.json')
            or detector['checkpoint_sha256']!=digest(pilot/'last.pt')):
        raise ValueError('几何诊断输入身份不符')
    protocol = {'pilot_sha256':digest(pilot/'summary.json'),'global_sha256':digest(global_review/'summary.json'),
                'source_sha256':digest(__file__),'cuts':list(DIAGNOSTIC_SCORES),'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('使用新诊断目录')
    atomic_json(path,protocol)
    data = SegmentationDataset(dataset,'AR','validation')
    dev = read(corpus/'development.json')
    misses = {row['uri']:{r['reference']:r['reason'] for r in row['unmatched_from_anchored_replay']}
              for row in read(global_review/'rows.json')}
    sources = {r['uri']:r['mask_uri'] for r in data.rows}
    if len(sources)!=276 or sources.keys()!=misses.keys() or sources.keys()!={r['uri'] for r in dev}:
        raise ValueError('开发清单不一致')
    saved = load_checkpoint(pilot/'last.pt')
    if saved['protocol_sha256']!=digest(pilot/'protocol.json'):
        raise ValueError('中心定位权重身份不符')
    torch.cuda.set_per_process_memory_fraction(.73)
    model = Detector().cuda()
    model.load_state_dict(saved['model'])
    trials = evaluate(model,data,dev,corpus,'development',DIAGNOSTIC_SCORES,output)
    rows = []
    groups = defaultdict(Counter)
    for item,trial in zip(dev,trials,strict=True):
        uri = item['uri']
        if trial['uri']!=uri:
            raise ValueError('诊断逐图身份不同')
        reference = np.load(data.source(sources[uri]),allow_pickle=False)
        shapes = prepare(corpus/'development'/item['file'],item)
        old_matches = {v['reference'] for v in trial['baseline']['matching_regions']}
        cases = collect_geometry(reference,old_matches,misses[uri],shapes,trial['standalone_proposals'])
        for case in cases:
            classes = ['all']
            if not case['s42_matched']:
                classes.append('s42_missed')
            if case['three_weight_miss']:
                classes.extend(['three_weight_missed',case['three_weight_miss']])
            if case['area']<256:
                classes.append('under_256_pixels')
            for key in classes:
                groups[key]['references'] += 1
                for field in ('perfect_box_passes_purity','perfect_ellipse_passes_both',
                              'perfect_ellipse_disconnected_from_s42','center_at_half_in_central_box',
                              'center_at_half_and_extent_pass'):
                    groups[key][field] += int(case[field])
        rows.append({'uri':uri,'date':item['date'],'regions':cases})
    atomic_json(output/'geometry.json',rows)
    summary = {'state':'completed','groups':dict(groups),'diagnostic_only_scores':{str(c):result(trials,c) for c in DIAGNOSTIC_SCORES},
               'scope':'Reference-informed template checks ignore competition between proposals; fixed score replay does not select a policy.',
               'geometry_sha256':digest(output/'geometry.json'),'development_sha256':digest(output/'development.json'),
               'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','global-review','pilot','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(args)),flush=True)
