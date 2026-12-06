"""Audit fixed, bounded shape growth around the enhanced AR candidates."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_consensus import MODELS, probability, regions
from .ar_dual_view_guard import checked_inputs, write_progress
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_seeded_extent import seeded_growth
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, output_path


ADDITIONAL_RADIUS = 12
MAX_ADDED_FRACTION = .75
ARMS = ('enhanced_support','dual_view_support')


def expand(base,support,kernel):
    allowed = (cv2.dilate(base.astype(np.uint8),kernel)>0) & support
    grown = seeded_growth(base,allowed)
    raster, _ = label(grown)
    result = base.copy()
    for index,box in enumerate(find_objects(raster),1):
        shape = raster[box]==index
        starting = np.count_nonzero(base[box]&shape)
        if np.count_nonzero(shape) <= (1+MAX_ADDED_FRACTION)*starting:
            result[box] |= shape
    return result


def run(dataset,experiment,diagnostic,extent,replay,guard,output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    checkpoint,lut = checked_inputs(dataset,experiment,diagnostic,extent,replay)
    report = read(guard/'error-audit/summary.json')
    if (report['test_accessed'] or report['checkpoint_sha256']!=checkpoint or report['state']!='completed'
            or report['rows_sha256']!=digest(guard/'error-audit/rows.json')):
        raise ValueError('需要已核验的范围不足报告')
    known = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'rows.json')}
    evidence = {r['uri']:r['unmatched'] for r in read(guard/'error-audit/rows.json')}
    preserved = {r['uri']:r['thresholds']['0.4']['score'] for r in read(extent/'rows.json')}
    source = {r['uri']:r for r in read(diagnostic/'case-index.json')
              if r['run_id']==MODELS[0] and r['split']==r['diagnostic_subset']=='validation'}
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or not known.keys()==preserved.keys()==source.keys()==evidence.keys()=={r['uri'] for r in data.rows}:
        raise ValueError('只允许同一批旧开发样本')
    lock = {'code':{name:digest(Path(__file__).with_name(name)) for name in
                    ('ar_dual_view_extent.py','ar_candidate_consensus.py','ar_seeded_extent.py','ar_weak_contrast_replay.py')},
            'baseline_sha256':digest(replay/'summary.json'),'error_audit_sha256':digest(guard/'error-audit/summary.json'),
            'checkpoint_sha256':checkpoint,'manifest_sha256':digest(dataset/'manifest-hashes.json'),
            'diagnostic_sha256':digest(diagnostic/'case-index.json'),'original_scores_sha256':digest(extent/'rows.json'),
            'radius':ADDITIONAL_RADIUS,'maximum_added_fraction':MAX_ADDED_FRACTION,
            'enhanced_probability_floor':.35,'dual_view_original_probability_floor':.30,
            'arms':list(ARMS),'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=lock:
        raise ValueError('补全协议身份变化，另建版本')
    atomic_json(plan,lock)
    plan_sha = digest(plan)
    kernel,fresh = (cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*k+1,)*2) for k in (RADIUS,ADDITIONAL_RADIUS))
    rows = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        model,info,saved = load_model(experiment,MODELS[0],dataset)
        del saved
        size = info['config']['size']
        resource = Resources('cuda')
        for i,item in enumerate(data.rows,1):
            if (output/'PAUSE').exists():
                return write_progress(output,'paused',evaluated=i-1,total=len(data))
            uri = item['uri']
            path = output/'partial'/f'{i:04}.json'
            cached = read(path)
            if cached:
                if cached['protocol_sha256']!=plan_sha or cached['uri']!=uri:
                    raise ValueError('补全缓存的原图或计算协议不符')
                rows.append(cached)
                continue
            original = probability(diagnostic,source[uri],checkpoint,item['mask_uri'])
            with Image.open(data.source(uri)) as image:
                q = predict(model,image.convert('L').point(lut),size,'cuda')
            ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
            base = regions(q,kernel)
            baseline = pair_regions(base,ref,'AR')
            if baseline!=known[uri] or pair_regions(regions(original,kernel),ref,'AR')!=preserved[uri]:
                raise ValueError('双视图基线未能逐图复算')
            weak = q>=.35
            masks = (expand(base,weak,fresh),expand(base,weak & (original>=.30),fresh))
            prior = matched_ids(baseline)
            incomplete = {hit['reference'] for entry in evidence[uri] if entry['reason']=='confined_but_incomplete'
                          for hit in entry['overlap'] if not hit['already_matched'] and hit['candidate_fraction']>=.5}
            row = {'uri':uri,'date':item['date'],'protocol_sha256':plan_sha,'arms':{}}
            for name,mask in zip(ARMS,masks,strict=True):
                score = pair_regions(mask,ref,'AR')
                if score['candidates']!=baseline['candidates']:
                    raise ValueError('补范围不应增加、丢掉或合并候选')
                found = matched_ids(score)
                row['arms'][name] = {'score':score,'gained':sorted(found-prior),'lost':sorted(prior-found),
                                     'recovered_confined':sorted((found-prior)&incomplete)}
            atomic_json(path,row)
            rows.append(row)
            if i%16==0 or i==len(data):
                resource.sample()
                write_progress(output,'running',stage='development',evaluated=i,total=len(data))
        usage = resource.sample()
    baseline = totals(list(known.values()))
    result = {}
    for name in ARMS:
        parts = [r['arms'][name] for r in rows]
        score = totals([r['score'] for r in parts])
        result[name] = {'score':score,'passes_gate':gate(baseline,score),
                        **{key:sum(len(r[key]) for r in parts) for key in ('gained','lost','recovered_confined')}}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','baseline':baseline,'results':result,'resource':usage,
              'protocol_sha256':plan_sha,'rows_sha256':digest(output/'rows.json'),'test_accessed':False,
              'deployed':False}
    atomic_json(output/'summary.json',report)
    write_progress(output,'completed')
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','diagnostic','extent','replay','guard','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    args = parser.parse_args()
    output = output_path(args.output,args.dataset)
    with exclusive(output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            write_progress(output,'failed',error=str(error))
            raise
