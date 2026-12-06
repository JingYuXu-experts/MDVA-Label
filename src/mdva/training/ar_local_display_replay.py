"""Measure spatial contrast correction on the same frozen AR weights and development images."""

from __future__ import annotations

import argparse
from pathlib import Path
import os

import cv2
import numpy as np
from PIL import Image
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_continuum_geometry import frame
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_three_view_select import as_mask, prepare
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = ('local_neutral','local_neutral_and_gain')
MID = 127.5
TOLERANCE = 14.
OUTER = 10.


def transformed(gray, disk, lut):
    """Estimate background from near-neutral pixels, keeping segmentation references out."""
    radius, center_x, center_y = disk
    y,x = np.ogrid[:gray.shape[0],:gray.shape[1]]
    distance = np.hypot(x-gray.shape[1]/2+.5-center_x,y-gray.shape[0]/2+.5-center_y)
    feather = np.clip((radius-distance)/OUTER,0.,1.).astype(np.float32)
    value = gray.astype(np.float32)-MID
    quiet = ((feather>0)&(np.abs(value)<=TOLERANCE)).astype(np.float32)
    spatial = lambda arr: cv2.GaussianBlur(arr,(0,0),16)
    support = spatial(quiet)
    denominator = np.maximum(support,.15)
    neutral = np.clip(spatial(quiet*value)/denominator,-4.,4.)
    variance = np.maximum(spatial(quiet*value**2)/denominator-neutral**2,0.)
    gain = np.clip(4./np.sqrt(variance+1.),1.,1.8)
    weight = feather * np.clip((support-.20)/.40,0.,1.)
    correction = (value-weight*neutral)
    # Apply gain gradually to the weak interval. Preserve strong signals, white border and unknown areas.
    weak = np.clip((24.-np.abs(value))/16.,0.,1.)
    local_gain = correction*(1.+weight*weak*(gain-1.))

    def mapped(working):
        pixels = np.rint(np.clip(working+MID,0,255)).astype(np.uint8)
        pixels[weight==0] = gray[weight==0]
        return lut[pixels]

    return mapped(correction),mapped(local_gain)


def summarize(rows, outcome):
    batch = [r['arms'][outcome] for r in rows]
    score = totals([r['score'] for r in batch])
    return {'score':score,**{key:sum(len(r[key]) for r in batch)
                            for key in ('gained','lost','complete_misses_recovered')}}


@torch.inference_mode()
def compare(model, size, data, source, corpus, partition, lut, target_cases, output):
    rows = []
    lookup = {record['uri']:record for record in data.rows}
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    monitor = Resources()
    for i,item in enumerate(source,1):
        if (output/'PAUSE').exists():
            return None
        uri = item['uri']
        entry = lookup[uri]
        with Image.open(data.source(uri)) as file:
            gray = np.array(file.convert('L'))
        label = np.load(data.source(entry['mask_uri']),allow_pickle=False)
        shapes = prepare(corpus/partition/item['file'],item)
        control = as_mask([s for s in shapes if s.view==0])
        before = item['scores'][MODELS[0]]
        if pair_regions(control,label,'AR')!=before:
            raise ValueError('增强输入基线未复现')
        disk = frame(gray)
        old_ids = matched_ids(before)
        if disk is None:
            masks = (control,control)
        else:
            masks = [regions(predict(model,Image.fromarray(pixels),size,'cuda'),kernel)
                     for pixels in transformed(gray,disk,lut)]
        results = {}
        for name,mask in zip(ARMS,masks,strict=True):
            result = pair_regions(mask,label,'AR')
            matched = matched_ids(result)
            additions = sorted(matched-old_ids)
            results[name] = {'score':result,'gained':additions,'lost':sorted(old_ids-matched),
                             'complete_misses_recovered':[a for a in additions if (uri,a) in target_cases]}
        rows.append({'uri':uri,'date':entry['date'],'frame_verified':disk is not None,'control':before,'arms':results})
        if i%16==0 or i==len(source):
            atomic_json(output/'progress.json',{'state':'running','pid':os.getpid(),'stage':partition,'evaluated':i,
                                               'total':len(source),'resource':monitor.sample(),'updated_utc':now()})
    atomic_json(output/(partition+'.json'),rows)
    baseline = totals([r['control'] for r in rows])
    score = {a:summarize(rows,a) for a in ARMS}
    return {'baseline':baseline,'arms':score,'geometry_verified':sum(r['frame_verified'] for r in rows)}


def run(dataset,experiment,corpus,replay,review,output):
    configure_environment()
    cv2.setNumThreads(1)
    archive,baseline,cases = (read(path/'summary.json') for path in (corpus,replay,review))
    manifest = digest(dataset/'manifest-hashes.json')
    frozen = read(replay/'protocol.json')
    checkpoint = digest(run_folder(experiment,MODELS[0])/'best.pt')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (archive,baseline,cases))
            or archive['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest or frozen['manifest_sha256']!=manifest
            or baseline['protocol_sha256']!=digest(replay/'protocol.json') or frozen['checkpoint_sha256']!=checkpoint
            or any(digest(corpus/(k+'.json'))!=archive['rows_sha256'][k] for k in ('hold','development'))
            or cases['cases_sha256']!=digest(review/'cases.json')):
        raise ValueError('研究权重、输入或旧开发归档身份不同')
    train = SegmentationDataset(dataset,'AR','train')
    development = SegmentationDataset(dataset,'AR','validation')
    held,dev = (read(corpus/(k+'.json')) for k in ('hold','development'))
    if (len(held)!=96 or len(dev)!=276 or {row['uri'] for row in dev}!={row['uri'] for row in development.rows}
            or not {row['uri'] for row in held}<={row['uri'] for row in train.rows}):
        raise ValueError('只能使用原训练留出图与开发图')
    targets = {(row['uri'],row['reference']) for row in read(review/'cases.json')}
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'checkpoints':{MODELS[0]:checkpoint},
                'corpus_sha256':digest(corpus/'summary.json'),'cases_sha256':cases['cases_sha256'],
                'controls_sha256':digest(replay/'summary.json'),'results_fixed_before_development':list(ARMS),
                'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('研究协议有变化')
    atomic_json(path,protocol)
    lut = np.asarray(frozen['display_luts'][frozen['arms'].index('contrast_stronger')],dtype=np.uint8)
    torch.cuda.set_per_process_memory_fraction(.73)
    model,config,checkpoint_data = load_model(experiment,MODELS[0],dataset)
    del checkpoint_data
    size = config['config']['size']
    report_hold = compare(model,size,train,held,corpus,'hold',lut,set(),output)
    if report_hold is None:
        return None
    qualified = [k for k,v in report_hold['arms'].items()
                 if gate(report_hold['baseline'],v['score'])]
    atomic_json(output/'hold-decision.json',{'qualified':qualified,'split':'train_hold','result':report_hold})
    report_dev = compare(model,size,development,dev,corpus,'development',lut,targets,output)
    if report_dev is None:
        return None
    intended = baseline['results']['contrast_stronger']['score']
    if report_dev['baseline']!=intended:
        raise ValueError('开发检出与历史弱对比基线不同')
    results = {key:{**row,'passes_gate':key in qualified and gate(intended,row['score'])}
               for key,row in report_dev['arms'].items()}
    summary = {'state':'completed','baseline':intended,'results':results,'hold_qualified':qualified,
               'geometry_verified':report_dev['geometry_verified'],'test_accessed':False,'deployed':False,
               'rows_sha256':digest(output/'development.json'),'protocol_sha256':digest(path),'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','corpus','replay','review','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            result = run(**vars(args))
            if result is None:
                atomic_json(args.output/'progress.json',{'state':'paused','updated_utc':now()})
            print(result,flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
