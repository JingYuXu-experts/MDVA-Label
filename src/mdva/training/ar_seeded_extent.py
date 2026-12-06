"""Test probability-supported growth of existing AR regions without joining them."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import label

from .ar_protected_merge import RADIUS, RUN_ID, gate, matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


SUPPORT_THRESHOLDS = (.40,.45)


def seeded_growth(base, support):
    """Only grow a connected support island that contains exactly one existing region."""
    parents,_ = label(support|base)
    children,n = label(base)
    membership = np.zeros(n+1,dtype=np.int32)
    np.maximum.at(membership,children[base],parents[base])
    counts = np.bincount(membership[1:],minlength=int(parents.max())+1)
    return base | (support & (counts[parents]==1))


def run(dataset, diagnostic, merge, previous, output):
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    study,identity = read(merge/'summary.json'),read(diagnostic/'identity.json')
    prior = read(previous/'summary.json')
    if (study['test_accessed'] or identity['test_accessed'] or prior['test_accessed']
            or study['rows_sha256']!=digest(merge/'rows.json') or prior['rows_sha256']!=digest(previous/'rows.json')):
        raise ValueError('必须使用可核验且未接触测试资料的旧开发记录')
    plan = {'code_sha256':digest(__file__),'merge_rows_sha256':study['rows_sha256'],'original_rows_sha256':prior['rows_sha256'],
            'index_sha256':digest(diagnostic/'case-index.json'),'dataset_sha256':digest(dataset/'manifest-hashes.json'),
            'maximum_distance_pixels':RADIUS,'support_thresholds':list(SUPPORT_THRESHOLDS),
            'selection_data':'No search; two predetermined thresholds applied to the full original validation set.',
            'test_accessed':False}
    target = output/'protocol.json'
    if target.exists() and read(target)!=plan:
        raise ValueError('区域修补对照协议已改变')
    atomic_json(target,plan)
    old = {row['uri']:row for row in read(merge/'rows.json')}
    original_misses = {row['uri']:{m['reference']:m['reason'] for m in row['miss_details']}
                       for row in read(previous/'rows.json')}
    records = {r['uri']:r for r in read(diagnostic/'case-index.json') if
               r['run_id']==RUN_ID and r['split']==r['diagnostic_subset']=='validation'}
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or not {r['uri'] for r in data.rows}==records.keys()==old.keys()==original_misses.keys():
        raise ValueError('开发清单范围不同')
    checkpoint = next(r['checkpoint_sha256'] for r in identity['checkpoints'] if r['id']==RUN_ID)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    for item in data.rows:
        uri = item['uri']
        record = records[uri]
        path = diagnostic/'probabilities'/RUN_ID/(record['sample_id']+'.npy')
        if (digest(path)!=record['probability_sha256'] or record['checkpoint_sha256']!=checkpoint
                or record['mask_uri']!=item['mask_uri']):
            raise ValueError('模型、概率缓存或标签校验失败')
        probabilities = np.load(path,allow_pickle=False)
        reference = np.load(data.source(item['mask_uri']),allow_pickle=False)
        if probabilities.shape!=reference.shape or not np.isfinite(probabilities).all():
            raise ValueError('概率缓存空间不配对或非有限')
        mask = (probabilities>=.5).astype(np.uint8)
        base = mask | cv2.morphologyEx(mask,cv2.MORPH_CLOSE,kernel)
        bounds = cv2.dilate(base,kernel)>0
        base = base>0
        before = old[uri]['trial']['short_gap']['score']
        if pair_regions(base,reference,'AR')!=before:
            raise ValueError('已留档强基线未复现')
        by_threshold = {}
        matched = matched_ids(before)
        for threshold in SUPPORT_THRESHOLDS:
            grown = seeded_growth(base,bounds & (probabilities>=threshold))
            score = pair_regions(grown,reference,'AR')
            new = matched_ids(score)
            if score['candidates']!=before['candidates']:
                raise ValueError('仅允许原候选增补范围，不得改变原候选数量')
            by_threshold[str(threshold)] = {'score':score,'gained':sorted(new-matched),'lost':sorted(matched-new),
                'original_error':{r:original_misses[uri].get(r,'matched_before_short_gap') for r in sorted(new-matched)}}
        rows.append({'uri':uri,'date':item['date'],'thresholds':by_threshold})
    baseline = study['results']['short_gap']
    scores = {}
    for threshold in map(str,SUPPORT_THRESHOLDS):
        values = [row['thresholds'][threshold] for row in rows]
        score = totals([r['score'] for r in values])
        errors = Counter(reason for r in values for reason in r['original_error'].values())
        scores[threshold] = {**score,'gained':sum(len(r['gained']) for r in values),
                             'lost':sum(len(r['lost']) for r in values),'gained_by_original_error':dict(errors),
                             'passes_development_gate':gate(baseline,score)}
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','results':scores,'images':len(rows),'paired_control':'existing short-gap replay',
              'protocol_sha256':digest(target),'rows_sha256':digest(output/'rows.json'),
              'test_accessed':False,'released':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','merge','previous','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
