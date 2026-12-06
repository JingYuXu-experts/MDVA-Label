"""Explain small-AR misses by replaying existing scores inside their original contours."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


CORE_CUTS = (.45, .50, .55, .60, .65, .70, .75, .80)


def support(scores, raster, reference, identifiers):
    by_id = find_objects(raster)
    result = []
    for item in identifiers:
        number, area = item['id'], item['area']
        pixels = reference == number
        intersect, n_intersect = np.unique(raster[pixels], return_counts=True)
        touching = [(int(n), int(hits)) for n,hits in zip(intersect, n_intersect, strict=True) if n]
        if not touching:
            result.append({'reference':number, 'area':area, 'cause':'no_overlap', 'passing_local_cores':[]})
            continue
        best, hits = max(touching, key=lambda pair: pair[1])
        box = by_id[best-1]
        candidate = raster[box]==best
        candidate_area = int(candidate.sum())
        size = scores[box]
        target = pixels[box]
        if 4*hits < 3*area:
            cause = 'reference_coverage_shortfall'
        elif 2*hits < candidate_area:
            cause = 'candidate_outline_too_wide'
        else:
            cause = 'other_candidate_or_peak_constraint'
        passing = []
        for candidate_id,_ in touching:
            window = by_id[candidate_id-1]
            values = scores[window]
            positive = pixels[window]
            mask = raster[window] == candidate_id
            for cutoff in CORE_CUTS:
                connected,count = label(mask&(values>=cutoff))
                for component in range(1,count+1):
                    inside = connected==component
                    portion = int((inside&positive).sum())
                    predicted = int(inside.sum())
                    if 4*portion >= 3*area and 2*portion >= predicted:
                        passing.append({'cutoff':cutoff, 'candidate':candidate_id, 'reference_pixels':portion,
                                        'candidate_pixels':predicted})
        result.append({'reference':number,'area':area,'cause':cause,'candidate':best,'candidate_area':candidate_area,
                       'covered_reference_pixels':hits,'covered_reference_fraction':hits/area,
                       'reference_fraction_of_candidate':hits/candidate_area,
                       'model_peak_in_reference':float(size[target&candidate].max()),
                       'model_peak_in_candidate':float(size[candidate].max()),'passing_local_cores':passing})
    return result


@torch.inference_mode()
def run(dataset, mining, training, archive, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    summary, previous = read(mining/'summary.json'), read(mining/'protocol.json')
    plan, training_summary = read(training/'protocol.json'), read(training/'summary.json')
    display = read(archive/'s42/protocol.json')
    checkpoint = training/'instance_coverage/last.pt'
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (summary,previous,plan,display,training_summary))
            or summary['state']!='completed' or training_summary['state']!='completed'
            or summary['protocol_sha256']!=digest(mining/'protocol.json')
            or summary['rows_sha256']!=digest(mining/'rows.json')
            or training_summary['protocol_sha256']!=digest(training/'protocol.json')
            or previous['weights_sha256']!=digest(checkpoint)
            or previous['display_sha256']!=digest(archive/'s42/protocol.json')
            or any(r['manifest_sha256']!=manifest for r in (previous,plan,display))):
        raise ValueError('复算需要冻结训练图与相同权重')
    rows = read(mining/'rows.json')
    if len(rows)!=72 or [r['uri'] for r in rows]!=previous['image_uris']:
        raise ValueError('小目标范围诊断的训练图名单变化')
    protocol = {'code_sha256':digest(__file__), 'manifest_sha256':manifest, 'cohort_sha256':summary['rows_sha256'],
                'weights_sha256':previous['weights_sha256'], 'core_cuts':list(CORE_CUTS),
                'purpose':'Geometry diagnosis on training images; label-guided choices cannot be deployed.',
                'test_accessed':False}
    target = output/'protocol.json'
    if target.exists() and read(target)!=protocol:
        raise ValueError('诊断协议改变')
    atomic_json(target,protocol)
    model,card = load_model(package,device='cpu')
    state = load_checkpoint(checkpoint)
    if (state['identity']!=read(checkpoint.parent/'identity.json') or state['epoch']!=plan['epochs']
            or card['weights_sha256']!=plan['weights_sha256']):
        raise ValueError('复算模型包与研究权重身份不符')
    model.load_state_dict(state['model'])
    del state
    torch.cuda.set_per_process_memory_fraction(.73)
    model.cuda().eval()
    resources = Resources()
    data = SegmentationDataset(dataset,'AR','train')
    registered = {r['uri']:r for r in data.rows}
    lookup = display['display_luts'][display['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    measurements, original = [], []
    fixed = {cut:[] for cut in CORE_CUTS}
    for row in rows:
        if (output/'PAUSE').exists():
            return {'state':'paused','test_accessed':False}
        uri = row['uri']
        if registered[uri]['mask_uri']!=row['mask_uri'] or digest(mining/row['raster'])!=row['raster_sha256']:
            raise ValueError('图像与候选身份变化')
        with Image.open(data.source(uri)) as image:
            predicted = predict(model,image.convert('L').point(lookup),card['config']['size'],'cuda')
        reference = np.load(data.source(row['mask_uri']),allow_pickle=False)
        raw = regions(predicted,kernel)
        with np.load(mining/row['raster'],allow_pickle=False) as saved:
            raster = saved['labels']
        if not np.array_equal(raw,raster>0):
            raise ValueError('冻结候选无法从既有权重复现')
        source_score = pair_regions(raw,reference,'AR')
        measures = support(predicted,raster,reference,row['small_references'])
        measurements.extend({**v,'uri':uri,'date':row['date']} for v in measures)
        original.append(source_score)
        for cut in CORE_CUTS:
            fixed[cut].append(pair_regions(raw&(predicted>=cut),reference,'AR'))
    atomic_json(output/'small-regions.json',measurements)
    result = {'state':'completed','images':len(rows),'small_regions':len(measurements),
              'causes':dict(Counter(r['cause'] for r in measurements)),
              'label_guided_local_core_pass':sum(bool(r['passing_local_cores']) for r in measurements),
              'original':totals(original),'fixed_global_core_only':{f'{c:.2f}':totals(s) for c,s in fixed.items()},
              'test_accessed':False,'deployed':False,'small_regions_sha256':digest(output/'small-regions.json'),
              'resource':resources.sample(),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','mining','training','archive','package','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'),exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(args)),flush=True)
