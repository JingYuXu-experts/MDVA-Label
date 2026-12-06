"""Replay prediction-only AR fragment joins on frozen development data."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import label

from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


RUN_ID = 'AR-A0-s42'
RADIUS = 8
ANCHOR_AREAS = (256, 512, 1024)


def protect_join(base, expanded, anchor_area):
    """Keep original pixels and disallow any new group joining two large candidates."""
    original, count = label(base)
    joined, groups = label(expanded)
    sizes = np.bincount(original.ravel(), minlength=count+1)
    parents = np.zeros(count+1, dtype=np.int32)
    np.maximum.at(parents, original[base], joined[base])
    anchors = (sizes[1:] >= anchor_area)
    counts = np.bincount(parents[1:][anchors], minlength=groups+1)
    return base | (expanded & (counts[joined]<2))


def candidates(probability):
    base = probability >= .5
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*RADIUS+1,)*2)
    joined = cv2.morphologyEx(base.astype(np.uint8), cv2.MORPH_CLOSE, kernel).astype(bool) | base
    return {'baseline':base, 'short_gap':joined,
            **{f'protect_{minimum}':protect_join(base,joined,minimum) for minimum in ANCHOR_AREAS}}


def matched_ids(score):
    return {row['reference'] for row in score['matching_regions']}


def trials(probability, reference):
    results = {k:pair_regions(v,reference,'AR') for k,v in candidates(probability).items()}
    original = matched_ids(results['baseline'])
    return {name:{'score':score, 'gained':sorted(matched_ids(score)-original),
                  'lost':sorted(original-matched_ids(score))} for name,score in results.items()}


def gate(baseline, result):
    before = baseline['unmatched_references'],baseline['unmatched']
    after = result['unmatched_references'],result['unmatched']
    return all(a <= b for a,b in zip(after,before,strict=True)) and any(
        10*a <= 9*b and a < b for a,b in zip(after,before,strict=True))


def run(dataset, diagnostic, previous, output):
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    dev = SegmentationDataset(dataset,'AR','validation')
    identity = read(diagnostic/'identity.json')
    report = read(diagnostic/'report.json')
    old_summary = read(previous/'summary.json')
    old_tradeoffs = read(previous/'closing8-tradeoffs.json')
    if identity['test_accessed'] or report['test_unlocked'] or report['state']!='completed':
        raise ValueError('只允许使用验证集的概率缓存')
    if old_summary['rows_sha256'] != digest(previous/'rows.json') or old_tradeoffs['source_rows_sha256'] != old_summary['rows_sha256']:
        raise ValueError('既有逐图基线身份不符')
    checkpoint = next(c['checkpoint_sha256'] for c in identity['checkpoints'] if c['id']==RUN_ID)
    index_path = diagnostic/'case-index.json'
    records = {r['uri']:r for r in read(index_path) if r['run_id']==RUN_ID and r['split']==r['diagnostic_subset']=='validation'}
    old = {r['uri']:r for r in read(previous/'rows.json')}
    if set(records)!=set(old) or set(old)!={r['uri'] for r in dev.rows} or len(old)!=276:
        raise ValueError('固定开发集范围发生变化')
    protocol = {'code':digest(__file__), 'scorer':digest(Path(__file__).with_name('recognition_approximate_audit.py')),
        'checkpoint_sha256':checkpoint,'manifest_sha256':digest(dataset/'manifest-hashes.json'),
        'baseline_sha256':old_summary['rows_sha256'],'cache_sha256':digest(index_path),
        'known_merge_cases_sha256':digest(previous/'closing8-tradeoffs.json'),'probability_threshold':.5,
        'short_gap_radius_pixels':RADIUS,'anchor_area_pixels':list(ANCHOR_AREAS),
        'test_accessed':False,'training_started':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('协议变化需要新研究目录')
    atomic_json(path,protocol)
    rows = []
    for i,item in enumerate(dev.rows,1):
        uri = item['uri']
        record = records[uri]
        cache = diagnostic/'probabilities'/RUN_ID/(record['sample_id']+'.npy')
        if record['checkpoint_sha256']!=checkpoint or record['mask_uri']!=item['mask_uri'] or digest(cache)!=record['probability_sha256']:
            raise ValueError('概率缓存或参考身份不符')
        probability = np.load(cache,allow_pickle=False)
        reference = np.load(dev.source(item['mask_uri']),allow_pickle=False)
        if probability.shape!=reference.shape or not np.isfinite(probability).all():
            raise ValueError('验证网格不一致或包含非有限值')
        trial = trials(probability,reference)
        original = old[uri]
        if trial['baseline']['score']!=original['base'] or trial['short_gap']['score']!=original['blind_closing']['8']['score']:
            raise ValueError('原始和短缝逐图结果没有复现')
        gained_reasons = {e['reference']:e['reason'] for e in original['miss_details']}
        for arm in trial.values():
            arm['gained_by_reason'] = dict(Counter(gained_reasons[r] for r in arm['gained']))
        rows.append({'uri':uri,'date':item['date'],'trial':trial})
        if i%32==0:
            atomic_json(output/'progress.json',{'state':'evaluating','images':i,'total':len(dev),'updated_utc':now()})
    by_uri = {r['uri']:r['trial'] for r in rows}
    results = {}
    for name in rows[0]['trial']:
        arms = [r['trial'][name] for r in rows]
        losses = [{'uri':r['uri'],'references':r['trial'][name]['lost']} for r in rows if r['trial'][name]['lost']]
        known = [{**case,'retained':case['reference'] in matched_ids(by_uri[case['uri']][name]['score'])}
                 for case in old_tradeoffs['lost']]
        reasons = Counter()
        for arm in arms:
            reasons.update(arm['gained_by_reason'])
        results[name] = {**totals([a['score'] for a in arms]),
            'gained':sum(len(a['gained']) for a in arms),'lost':sum(len(a['lost']) for a in arms),
            'gained_by_reason':dict(reasons),'lost_reference_cases':losses,'five_original_merge_cases':known,
            'known_merge_cases_retained':sum(c['retained'] for c in known)}
    for score in results.values():
        score['passes_10_percent_over_current_model'] = gate(results['baseline'],score)
        score['passes_10_percent_over_short_gap'] = gate(results['short_gap'],score)
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','updated_utc':now(),'images':len(rows),'results':results,
        'protocol_sha256':digest(path),'rows_sha256':digest(output/'rows.json'),
        'split':'validation','test_accessed':False,'trained':False,'released':False}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','images':len(rows),'total':len(rows),'updated_utc':now()})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','previous','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    run(**vars(parser.parse_args()))
