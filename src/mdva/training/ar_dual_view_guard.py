"""Compare AR shapes in two display views and route weak candidates to review."""

from __future__ import annotations

import argparse
from collections import Counter
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, find_objects, label
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
import torch

from .ar_candidate_consensus import MODELS, probability, regions
from .ar_grouped_cohorts import identities, observation_groups
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_scale_study import cohort_rows
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = ('enhanced_review', 'guarded_shape', 'guarded_shape_review')
FEATURES = ('log_area', 'fill_fraction', 'log_aspect', 'radius', 'own_mean', 'own_p90', 'own_strong_fraction',
            'other_mean', 'other_p90', 'other_above_half', 'other_mask_fraction', 'other_components',
            'gray_p90_distance_from_midpoint', 'strong_positive_gray_fraction', 'strong_negative_gray_fraction')
REVIEW_ARMS = ('enhanced_review', 'guarded_shape_review')


def box(case):
    return tuple(slice(a, b) for a, b in case['bounds'])


def describe(gray, own, cross, other_raster, raster):
    rows = []
    for index, bounds in enumerate(find_objects(raster), 1):
        component = raster[bounds] == index
        a = own[bounds][component]
        b = cross[bounds][component]
        counterpart = other_raster[bounds][component]
        values = gray[bounds][component].astype(np.float32)-127.5
        sy, sx = bounds
        width, height = sx.stop-sx.start, sy.stop-sy.start
        y, x = np.nonzero(component)
        center = np.hypot(y.mean()+sy.start-511.5, x.mean()+sx.start-511.5)/(1024/2.2)
        ids = np.unique(counterpart[counterpart>0])
        features = [np.log1p(len(y)),len(y)/(width*height),abs(np.log(width/height)),center,
                    a.mean(),np.quantile(a,.9),np.mean(a>=.7),b.mean(),np.quantile(b,.9),np.mean(b>=.5),
                    np.mean(counterpart>0),len(ids),np.quantile(np.abs(values),.9),
                    np.mean(values>=8),np.mean(values<=-8)]
        rows.append({'id':index,'features':[float(v) for v in features],
                     'other':ids.tolist(),'bounds':[(s.start,s.stop) for s in bounds]})
    return rows


def candidates(gray, original, enhanced, kernel):
    """Proposals use only inputs; alternative shapes cannot join other regions."""
    raw, _ = label(regions(original,kernel))
    bright, _ = label(regions(enhanced,kernel))
    source = describe(gray,original,enhanced,bright,raw)
    align = describe(gray,enhanced,original,raw,bright)
    for case in align:
        case['alternative'] = None
        if len(case['other'])!=1:
            continue
        alt = source[case['other'][0]-1]
        if alt['other']!=[case['id']]:
            continue
        bounds = tuple(slice(max(s.start-1,0),min(s.stop+1,n)) for s,n in zip(box(alt),raw.shape,strict=True))
        touches = np.unique(bright[bounds][binary_dilation(raw[bounds]==alt['id'])])
        if set(touches)<={0,case['id']}:
            case['alternative'] = alt
    return raw,bright,align


def annotate(cases, scores):
    original, enhanced = ({r['candidate']:r['reference'] for r in score['matching_regions']} for score in scores)
    for case in cases:
        case['reference'] = enhanced.get(case['id'])
        alt = case['alternative']
        if alt:
            alt['reference'] = original.get(alt['id'])


def rank(cases, policy):
    variants = [v for case in cases for v in (case,case['alternative']) if v is not None]
    if not variants:
        return
    x = np.asarray([v['features'] for v in variants])
    score = ((x-policy['mean'])/policy['scale'])@policy['weights']+policy['intercept']
    for variant,value in zip(variants,score,strict=True):
        variant['rank_score'] = float(value)


def selected(case, margin):
    alt = case['alternative']
    if margin is not None and alt and alt['rank_score']-case['rank_score']>margin:
        return alt
    return case


def fit_policy(train, hold):
    variants = [v for row in train for c in row['cases'] for v in (c,c['alternative']) if v is not None]
    features = np.asarray([v['features'] for v in variants])
    truth = [v['reference'] is not None for v in variants]
    counts = Counter(truth)
    if min(counts[True],counts[False])<25:
        raise ValueError('复核器训练样本中有效匹配或未匹配太少')
    scaler = StandardScaler().fit(features)
    model = LogisticRegression(C=1,class_weight='balanced',max_iter=1000,random_state=2026)
    model.fit(scaler.transform(features),truth)
    fitted = {'mean':scaler.mean_.tolist(),'scale':scaler.scale_.tolist(),'weights':model.coef_[0].tolist(),
              'intercept':float(model.intercept_[0]),'features':list(FEATURES),'score_calibrated':False}
    cases = [c for r in hold for c in r['cases']]
    rank(cases,fitted)
    baseline = sum(c['reference'] is not None for c in cases)
    if baseline<20:
        raise ValueError('训练阈值组的匹配数不足')
    options = []
    for margin in (0.,.25,.5,1.,2.):
        choices = [(c,selected(c,margin)) for c in cases]
        gains = sum(a['reference'] is None and b['reference'] is not None for a,b in choices)
        losses = sum(a['reference'] is not None and a['reference']!=b['reference'] for a,b in choices)
        if losses==0 and gains:
            options.append((gains,margin))
    fitted['margin'] = max(options)[1] if options else None
    fitted['cutoffs'] = {}
    for name in REVIEW_ARMS:
        choices = [selected(c,fitted['margin']) if name=='guarded_shape_review' else c for c in cases]
        fitted['cutoffs'][name] = min(c['rank_score'] for c in choices if c['reference'] is not None)
    fitted.update(fit_components=len(variants),fit_matched=counts[True],hold_components=len(cases),hold_matched=baseline)
    return fitted


def apply_policy(raw, bright, cases, fitted):
    rank(cases,fitted)
    masks = {name:np.zeros(bright.shape,dtype=bool) for name in ARMS}
    changes = {name:{'swapped':[],'deferred':[]} for name in ARMS}
    for case in cases:
        for name in ARMS:
            chosen = selected(case,fitted['margin']) if name!='enhanced_review' else case
            if name in REVIEW_ARMS and chosen['rank_score']<fitted['cutoffs'][name]:
                changes[name]['deferred'].append(case['id'])
                continue
            if chosen is not case:
                changes[name]['swapped'].append(case['id'])
            bounds = box(chosen)
            source = bright if chosen is case else raw
            masks[name][bounds] |= source[bounds]==chosen['id']
    return masks,changes


def grouped_split(data, chosen):
    selected_uris = {r['uri'] for r in chosen}
    groups = [[r for r in group if r['uri'] in selected_uris] for group in observation_groups(data.rows)]
    fit, hold = [], []
    for group in sorted((g for g in groups if g),key=lambda g:min(r['date'] for r in g)):
        (hold if len(hold)<96 and len(group)<=48 else fit).extend(group)
    if not (72<=len(hold)<=144 and len(hold)+len(fit)==len(chosen)):
        raise ValueError('不能划出足量的独立阈值组')
    if set().union(*(identities(r) for r in hold)) & set().union(*(identities(r) for r in fit)):
        raise ValueError('训练与阈值组活动区重合')
    return {'fit':fit,'hold':hold}


def checked_inputs(dataset, experiment, diagnostic, extent, replay):
    enhanced = read(replay/'summary.json')
    protocol = read(replay/'protocol.json')
    originals = read(extent/'summary.json')
    checkpoint = digest(run_folder(experiment,MODELS[0])/'best.pt')
    manifest = digest(dataset/'manifest-hashes.json')
    index = digest(diagnostic/'case-index.json')
    if (enhanced['test_accessed'] or originals['test_accessed'] or enhanced['state']!='completed'
            or protocol['run_id']!=MODELS[0] or protocol['checkpoint_sha256']!=checkpoint
            or protocol['manifest_sha256']!=manifest or protocol['diagnostic_index_sha256']!=index
            or enhanced['protocol_sha256']!=digest(replay/'protocol.json')
            or enhanced['rows_sha256']!=digest(replay/'rows.json') or originals['rows_sha256']!=digest(extent/'rows.json')):
        raise ValueError('固定双视图基线或数据身份变化')
    lut = protocol['display_luts'][protocol['arms'].index('contrast_stronger')]
    return checkpoint,lut


def run(dataset, experiment, diagnostic, extent, replay, cohort, output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    identifier = MODELS[0]
    checkpoint,lut = checked_inputs(dataset,experiment,diagnostic,extent,replay)
    before = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'rows.json')}
    original_scores = {r['uri']:r['thresholds']['0.4']['score'] for r in read(extent/'rows.json')}
    development = SegmentationDataset(dataset,'AR','validation')
    training = SegmentationDataset(dataset,'AR','train')
    splits = grouped_split(training,cohort_rows(training,read(cohort)))
    index = {r['uri']:r for r in read(diagnostic/'case-index.json')
             if r['run_id']==identifier and r['split']==r['diagnostic_subset']=='validation'}
    if (len(development)!=276 or not before.keys()==original_scores.keys()==index.keys()=={r['uri'] for r in development.rows}
            or sum(s['matched'] for s in before.values())!=569):
        raise ValueError('只允许使用已登记的双视图开发集')
    files = ('ar_dual_view_guard.py','ar_weak_contrast_replay.py','ar_grouped_cohorts.py',
             'ar_candidate_consensus.py','recognition_approximate_audit.py')
    lock = {'code':{name:digest(Path(__file__).with_name(name)) for name in files},
            'manifest_sha256':digest(dataset/'manifest-hashes.json'),'cohort_sha256':digest(cohort),
            'checkpoint_sha256':checkpoint,'replay_sha256':digest(replay/'summary.json'),
            'original_rows_sha256':digest(extent/'rows.json'),'index_sha256':digest(diagnostic/'case-index.json'),
            'training_splits':{k:[r['uri'] for r in rows] for k,rows in splits.items()},
            'arms':list(ARMS),'test_accessed':False,'deployed':False}
    frozen = output/'protocol.json'
    if frozen.exists() and read(frozen)!=lock:
        raise ValueError('复核协议发生变化，另建版本')
    atomic_json(frozen,lock)
    protocol_sha = digest(frozen)
    finished = read(output/'summary.json')
    if finished and finished['protocol_sha256']==protocol_sha and finished['rows_sha256']==digest(output/'rows.json'):
        return finished
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)

    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        model,info,saved = load_model(experiment,identifier,dataset)
        del saved
        size = info['config']['size']
        monitor = Resources('cuda')

        def snapshots(data, items, stage, policy=None, policy_sha=None):
            for i,item in enumerate(items,1):
                if (output/'PAUSE').exists():
                    return
                uri = item['uri']
                saved_row = output/'partial'/stage/f'{i:04}.json'
                identity = {'uri':uri,'date':item['date'],'protocol_sha256':protocol_sha,'policy_sha256':policy_sha}
                cached = read(saved_row)
                if cached:
                    if any(cached[k]!=v for k,v in identity.items()):
                        raise ValueError('中断缓存身份不符')
                    yield cached
                    continue
                with Image.open(data.source(uri)) as image:
                    gray = image.convert('L')
                p = (probability(diagnostic,index[uri],checkpoint,item['mask_uri']) if policy
                     else predict(model,gray,size,'cuda'))
                q = predict(model,gray.point(lut),size,'cuda')
                raw,bright,cases = candidates(np.asarray(gray),p,q,kernel)
                ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
                a,b = (pair_regions(raster>0,ref,'AR') for raster in (raw,bright))
                row = {**identity,'cases':cases}
                if policy:
                    if a!=original_scores[uri] or b!=before[uri]:
                        raise ValueError('双视图基线未能逐图复现')
                    masks,changes = apply_policy(raw,bright,cases,policy)
                    old = matched_ids(b)
                    row['arms'] = {}
                    for name,mask in masks.items():
                        score = pair_regions(mask,ref,'AR')
                        after = matched_ids(score)
                        row['arms'][name] = {'score':score,**changes[name],'gained':sorted(after-old),'lost':sorted(old-after)}
                annotate(cases,(a,b))
                atomic_json(saved_row,row)
                if i%16==0 or i==len(items):
                    monitor.sample()
                    write_progress(output,'running',stage=stage,pid=os.getpid(),evaluated=i,total=len(items))
                yield row

        fitted_data = {k:list(snapshots(training,rows,k)) for k,rows in splits.items()}
        if any(len(fitted_data[k])!=len(items) for k,items in splits.items()):
            return write_progress(output,'paused')
        fitted = fit_policy(fitted_data['fit'],fitted_data['hold'])
        policy_path = output/'policy.json'
        if policy_path.exists() and read(policy_path)!=fitted:
            raise ValueError('冻结复核策略发生变化')
        atomic_json(policy_path,fitted)
        policy_sha = digest(policy_path)
        rows = list(snapshots(development,development.rows,'development',fitted,policy_sha))
        if len(rows)!=len(development):
            return write_progress(output,'paused')
        usage = monitor.sample()

    baseline = totals(list(before.values()))
    result = {}
    for name in ARMS:
        parts = [r['arms'][name] for r in rows]
        score = totals([r['score'] for r in parts])
        review = sum(len(r['deferred']) for r in parts)
        result[name] = {'score':score,'passes_automatic_gate':gate(baseline,score),'review_candidates':review,
                        'unmatched_plus_review':score['unmatched']+review,
                        **{key:sum(len(r[key]) for r in parts) for key in ('gained','lost','swapped')}}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','baseline':baseline,'results':result,'resource':usage,
              'reviewer_fit_images':len(splits['fit']),'reviewer_threshold_images':len(splits['hold']),
              'protocol_sha256':protocol_sha,'policy_sha256':policy_sha,'rows_sha256':digest(output/'rows.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    write_progress(output,'completed')
    return report


def write_progress(output,state,**details):
    record = {'state':state,'updated_utc':now(),**details}
    atomic_json(output/'progress.json',record)
    return record


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','diagnostic','extent','replay','cohort','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    args = parser.parse_args()
    output = output_path(args.output,args.dataset)
    with exclusive(output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            write_progress(output,'failed',error=str(error))
            raise
