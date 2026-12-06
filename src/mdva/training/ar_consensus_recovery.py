"""Replay cross-seed support for AR coverage and missed-region recovery."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import binary_dilation, label

from .ar_candidate_consensus import MODELS, probability, regions
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_seeded_extent import seeded_growth
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


RAW_SUPPORT = .40
LOW_PRIMARY_LIMIT = .25
NEW_OBJECT_THRESHOLD = .55
NEW_OBJECT_MIN_AREA = 64


def variants(primary, second, third, kernel):
    base = regions(primary, kernel)
    vicinity = cv2.dilate(base.astype(np.uint8),kernel)>0
    both = np.minimum(second,third)
    supported = (both>=RAW_SUPPORT)&(primary>=LOW_PRIMARY_LIMIT)&vicinity
    grown = seeded_growth(base,supported)
    candidates,count = label(both>=NEW_OBJECT_THRESHOLD)
    touched = np.unique(candidates[binary_dilation(grown)])
    keep = np.bincount(candidates.ravel(), minlength=count+1)>=NEW_OBJECT_MIN_AREA
    keep[touched] = False
    keep[0] = False
    return {'baseline':base,'supported_extent':grown,'supported_extent_with_new':grown|keep[candidates]}


def run(dataset, diagnostic, prior, output):
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    idx = diagnostic/'case-index.json'
    identities = read(diagnostic/'identity.json')
    old = read(prior/'summary.json')
    if identities['test_accessed'] or old['test_accessed'] or old['rows_sha256']!=digest(prior/'rows.json'):
        raise ValueError('必须沿用未接触盲测的已核验基线')
    before = {r['uri']:r['thresholds']['0.4']['score'] for r in read(prior/'rows.json')}
    checkpoints = {r['id']:r['checkpoint_sha256'] for r in identities['checkpoints'] if r['id'] in MODELS}
    records = {name:{} for name in MODELS}
    for r in read(idx):
        if r['run_id'] in records and r['split']==r['diagnostic_subset']=='validation':
            records[r['run_id']][r['uri']] = r
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or {r['uri'] for r in data.rows}!=before.keys() or any(v.keys()!=before.keys() for v in records.values()):
        raise ValueError('开发样本未在三个权重间完整配对')
    protocol = {'code_sha256':digest(__file__),'index_sha256':digest(idx),'baseline_sha256':old['rows_sha256'],
                'checkpoints':checkpoints,'minimum_secondary_support':RAW_SUPPORT,'minimum_primary_support':LOW_PRIMARY_LIMIT,
                'new_candidate_threshold':NEW_OBJECT_THRESHOLD,'new_candidate_min_area':NEW_OBJECT_MIN_AREA,'radius':RADIUS,
                'comment':'Two frozen complementary priors, no validation-based threshold search.',
                'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('已登记的开发对照不能覆盖')
    atomic_json(plan,protocol)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    for number,item in enumerate(data.rows,1):
        uri = item['uri']
        args = [probability(diagnostic,records[name][uri],checkpoints[name],item['mask_uri']) for name in MODELS]
        truth = np.load(data.source(item['mask_uri']),allow_pickle=False)
        masks = variants(*args,kernel)
        measured = {name:pair_regions(binary,truth,'AR') for name,binary in masks.items()}
        if (measured['baseline']!=before[uri] or
                measured['supported_extent']['candidates']!=before[uri]['candidates']):
            raise ValueError('原有区域和严格补全对照不一致')
        original = matched_ids(before[uri])
        comparison = {}
        for mode,score in measured.items():
            matched = matched_ids(score)
            gains = matched-original
            previous_coverage = set(np.unique(truth[masks['baseline']]))
            comparison[mode] = {'score':score,'gained':sorted(gains),'lost':sorted(original-matched),
                'gained_previous_zero_overlap':sorted(gains-previous_coverage)}
        rows.append({'uri':uri,'date':item['date'],'arms':comparison})
        if number%48==0:
            atomic_json(output/'progress.json',{'state':'validation','images':number,'total':len(data),'updated_utc':now()})
    summary = {}
    for key in rows[0]['arms']:
        arms = [r['arms'][key] for r in rows]
        score = totals([r['score'] for r in arms])
        counts = Counter()
        for evidence in arms:
            counts.update({name:len(evidence[name]) for name in ('gained','lost','gained_previous_zero_overlap')})
        summary[key] = {**score,**counts,'passes_gate':gate(old['results']['0.4'],score)}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','results':summary,'images':len(rows),'protocol_sha256':digest(plan),
              'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'released':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','prior','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
