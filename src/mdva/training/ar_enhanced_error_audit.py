"""Partition remaining AR errors using exactly the frozen enhanced predictions."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import CANDIDATE_FLOOR, REFERENCE_FLOOR, pair_regions
from .run_locations import run_folder
from .runtime import configure_environment, digest, exclusive, now, output_path


def describe(raster, reference, score):
    by_candidate = {r['candidate']:r['reference'] for r in score['matching_regions']}
    found = set(by_candidate.values())
    ref_area = dict(zip(*np.unique(reference,return_counts=True),strict=True))
    rows = []
    for i,coords in enumerate(find_objects(raster),1):
        if i in by_candidate:
            continue
        mask = raster[coords]==i
        area = int(mask.sum())
        counts = dict(zip(*np.unique(reference[coords][mask],return_counts=True),strict=True))
        hits = [{'reference':int(ref),'candidate_fraction':int(n)/area,'reference_fraction':int(n)/int(ref_area[ref]),
                 'already_matched':ref in found} for ref,n in counts.items() if ref]
        unseen = [r for r in hits if not r['already_matched']]
        if not hits:
            reason = 'outside_all_reference'
        elif not unseen:
            reason = 'only_touches_already_matched'
        elif any(r['reference_fraction']>=REFERENCE_FLOOR for r in unseen):
            reason = 'covers_reference_with_excess_area'
        elif any(r['candidate_fraction']>=CANDIDATE_FLOOR for r in unseen):
            reason = 'confined_but_incomplete'
        else:
            reason = 'scattered_or_boundary'
        rows.append({'component':i,'area':area,'reason':reason,'overlap':hits})
    return rows


def run(dataset, experiment, replay, guard):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(guard/'error-audit',dataset)
    enhanced, plan = (read(replay/name) for name in ('summary.json','protocol.json'))
    result = read(guard/'summary.json')
    checkpoint = run_folder(experiment,MODELS[0])/'best.pt'
    if (enhanced['test_accessed'] or result['test_accessed'] or plan['checkpoint_sha256']!=digest(checkpoint)
            or enhanced['protocol_sha256']!=digest(replay/'protocol.json') or enhanced['rows_sha256']!=digest(replay/'rows.json')
            or result['rows_sha256']!=digest(guard/'rows.json')):
        raise ValueError('增强基线或候选复核身份不符')
    baseline = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'rows.json')}
    dual = {r['uri']:r for r in read(guard/'rows.json')}
    dev = SegmentationDataset(dataset,'AR','validation')
    if len(dev)!=276 or not baseline.keys()==dual.keys()=={r['uri'] for r in dev.rows}:
        raise ValueError('只允许旧开发集')
    lut = plan['display_luts'][plan['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        model,info,saved = load_model(experiment,MODELS[0],dataset)
        del saved
        size = info['config']['size']
        for item in dev.rows:
            uri = item['uri']
            with Image.open(dev.source(uri)) as im:
                image = im.convert('L').point(lut)
            p = predict(model,image,size,'cuda')
            proposal = regions(p,kernel)
            ref = np.load(dev.source(item['mask_uri']),allow_pickle=False)
            score = pair_regions(proposal,ref,'AR')
            if score!=baseline[uri]:
                raise ValueError('增强预测无法逐图复算')
            raster,_ = label(proposal)
            entries = describe(raster,ref,score)
            state = dual[uri]
            deferred = set(state['arms']['enhanced_review']['deferred'])
            sources = {c['id']:c for c in state['cases']}
            for entry in entries:
                i = entry['component']
                entry.update(routed_to_review=i in deferred,overlap_original_view=bool(sources[i]['other']))
            rows.append({'uri':uri,'date':item['date'],'unmatched':entries})
    audit = [e for row in rows for e in row['unmatched']]
    if len(audit)!=347 or sum(e['routed_to_review'] for e in audit)!=51:
        raise ValueError('未匹配和复核总数与对照不同')
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','images':len(rows),'checkpoint_sha256':digest(checkpoint),
              'dual_report_sha256':digest(guard/'summary.json'),'code_sha256':digest(__file__),
              'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'updated_utc':now(),
              'categories':{name:dict(Counter(e['reason'] for e in audit if e['routed_to_review']==review))
                            for name,review in (('automatic',False),('review',True))}}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','replay','guard'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
