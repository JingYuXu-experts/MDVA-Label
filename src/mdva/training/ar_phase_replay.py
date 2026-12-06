"""Check whether changing the sampling phase recovers real AR structures with fixed weights."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


OFFSETS = ((0,0),(-8,-8),(-8,8),(8,-8),(8,8))
ARMS = ('mean','median','max_agreement')


def translate(array, dy, dx):
    y = np.clip(np.arange(array.shape[0])-dy,0,array.shape[0]-1)
    x = np.clip(np.arange(array.shape[1])-dx,0,array.shape[1]-1)
    return array[np.ix_(y,x)]


def restore(values, base, dy, dx):
    aligned = translate(values,-dy,-dx)
    h,w = aligned.shape
    valid_y = (np.arange(h)+dy>=0)&(np.arange(h)+dy<h)
    valid_x = (np.arange(w)+dx>=0)&(np.arange(w)+dx<w)
    return np.where(valid_y[:,None]&valid_x[None,:],aligned,base)


def fusion(views):
    values = np.stack(views)
    median = np.median(values,axis=0)
    # Permit a higher score only when at least three views support the structure.
    consistent = np.where(np.count_nonzero(values>=.4,axis=0)>=3,np.maximum(values[0],median),median)
    return values.mean(axis=0),median,consistent


@torch.inference_mode()
def replay(model,size,gray):
    base = predict(model,Image.fromarray(gray),size,'cuda')
    views = [base]
    for dy,dx in OFFSETS[1:]:
        shifted = translate(gray,dy,dx)
        raw = predict(model,Image.fromarray(shifted),size,'cuda')
        views.append(restore(raw,base,dy,dx))
    return base,fusion(views)


def run(dataset,experiment,corpus,archive,missed,output):
    configure_environment()
    cv2.setNumThreads(1)
    prior,origin = read(corpus/'summary.json'),read(archive/'s42/summary.json')
    snapshot = read(archive/'s42/protocol.json')
    complete = read(missed/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    quiet = read(archive/'quiet/summary.json')
    checkpoint = digest(run_folder(experiment,MODELS[0])/'best.pt')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (prior,origin,complete,quiet))
            or complete['cases_sha256']!=digest(missed/'cases.json')
            or quiet['rows_sha256']!=digest(archive/'quiet/rows.json')
            or snapshot['manifest_sha256']!=manifest or snapshot['checkpoint_sha256']!=checkpoint
            or origin['protocol_sha256']!=digest(archive/'s42/protocol.json')
            or prior['protocol_sha256']!=digest(corpus/'protocol.json')
            or any(prior['rows_sha256'][k]!=digest(corpus/(k+'.json')) for k in ('hold','development'))):
        raise ValueError('只复算原有训练留出与旧开发资料')
    old_misses = {(r['uri'],r['reference']) for r in read(missed/'cases.json')}
    lut = snapshot['display_luts'][snapshot['arms'].index('contrast_stronger')]
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'checkpoint_sha256':checkpoint,
                'source_sha256':digest(corpus/'summary.json'),'offsets':[list(v) for v in OFFSETS],
                'arms':list(ARMS),'old_quiet_screen_sha256':digest(archive/'quiet/summary.json'),
                'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('采样相位复算参数已变化')
    atomic_json(plan,protocol)
    torch.cuda.set_per_process_memory_fraction(.73)
    model,config,saved = load_model(experiment,MODELS[0],dataset)
    del saved
    resolution = config['config']['size']
    resources = Resources()
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    evaluation = {}
    for part,split,expected in (('hold','train',96),('development','validation',276)):
        data = SegmentationDataset(dataset,'AR',split)
        available = {r['uri']:r for r in data.rows}
        cohort = read(corpus/(part+'.json'))
        if len(cohort)!=expected or len({r['uri'] for r in cohort})!=expected:
            raise ValueError('冻结复算范围改变')
        rows = []
        for i,item in enumerate(cohort,1):
            if (output/'PAUSE').exists():
                return None
            uri = item['uri']
            row = available[uri]
            with Image.open(data.source(uri)) as source:
                gray = np.array(source.convert('L').point(lut))
            reference = np.load(data.source(row['mask_uri']),allow_pickle=False)
            control, alternatives = replay(model,resolution,gray)
            baseline = pair_regions(regions(control,kernel),reference,'AR')
            if baseline!=item['scores'][MODELS[0]]:
                raise ValueError('模型原位置推理无法复现冻结结果')
            old = matched_ids(baseline)
            result = {}
            for name,values in zip(ARMS,alternatives,strict=True):
                score = pair_regions(regions(values,kernel),reference,'AR')
                matches = matched_ids(score)
                result[name] = {'score':score,'gained':sorted(matches-old),'lost':sorted(old-matches),
                                'recovered_complete_misses':sorted(n for n in matches-old if (uri,n) in old_misses)}
            rows.append({'uri':uri,'date':row['date'],'baseline':baseline,'arms':result})
            if i%16==0 or i==expected:
                atomic_json(output/'progress.json',{'state':'running','pid':os.getpid(),'split':part,
                                                   'processed':i,'total':expected,'resource':resources.sample(),
                                                   'updated_utc':now()})
        atomic_json(output/(part+'.json'),rows)
        control = totals([row['baseline'] for row in rows])
        arms = {}
        for name in ARMS:
            cases = [r['arms'][name] for r in rows]
            score = totals([r['score'] for r in cases])
            arms[name] = {'score':score,'passes_gate':gate(control,score),
                          **{key:sum(len(r[key]) for r in cases) for key in ('gained','lost','recovered_complete_misses')}}
        evaluation[part] = {'baseline':control,'arms':arms,'rows_sha256':digest(output/(part+'.json'))}
    screening = []
    for case in read(archive/'quiet/rows.json'):
        file = data.source(case['uri'])
        if digest(file)!=case['image_sha256']:
            raise ValueError('历史筛查图指纹变化')
        with Image.open(file) as source:
            pixels = np.array(source.convert('L').point(lut))
        control, alternatives = replay(model,resolution,pixels)
        counts = {'baseline':label(regions(control,kernel))[1],
                  **{name:label(regions(v,kernel))[1] for name,v in zip(ARMS,alternatives,strict=True)}}
        screening.append({'date':case['date'],'counts':counts})
    stats = {name:sum(s['counts'][name]>0 for s in screening) for name in ('baseline',*ARMS)}
    if len(screening)!=quiet['images'] or stats['baseline']!=quiet['enhanced_images_with_candidates']:
        raise ValueError('历史筛查基线与旧记录不同')
    atomic_json(output/'quiet.json',screening)
    held,dev = (evaluation[k] for k in ('hold','development'))
    passed = [name for name in ARMS if dev['arms'][name]['passes_gate'] and
              held['arms'][name]['score']['matched']>=held['baseline']['matched'] and
              held['arms'][name]['score']['unmatched']<=held['baseline']['unmatched'] and
              stats[name]<=stats['baseline']]
    result = {'state':'completed','parts':evaluation,'passed':passed,'quiet_screen_counts':stats,
              'quiet_screen_images':len(screening),'quiet_is_verified_negative':False,'resource':resources.sample(),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','corpus','archive','missed','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            report = run(**vars(args))
            atomic_json(args.output/'progress.json',{'state':'completed' if report else 'paused','updated_utc':now()})
            print(report,flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
