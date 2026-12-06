"""Prepare train-only magnetogram crops for learning instance boundaries around a proposal."""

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
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


MARGIN = 64
GRID = 192
MAX_CROP = 320


def crop_roi(bounds,shape):
    """Keep local context at the solar image border without fabricating pixels."""
    side = max(s.stop-s.start for s in bounds)+2*MARGIN
    if side>MAX_CROP or any(n<side for n in shape):
        return None
    offset = [min(max((s.start+s.stop-side)//2,0),n-side) for s,n in zip(bounds,shape,strict=True)]
    return tuple(slice(v,v+side) for v in offset)


def generate(gray,prediction,reference,kernel):
    raster,_ = label(regions(prediction,kernel))
    ids,sizes = np.unique(reference,return_counts=True)
    reference_sizes = dict(zip(ids,sizes,strict=True))
    batch, candidates = [], []
    for i,bounds in enumerate(find_objects(raster),1):
        pixels = raster[bounds]==i
        values,counts = np.unique(reference[bounds][pixels],return_counts=True)
        foreground = sorted((int(n),int(key)) for key,n in zip(values,counts,strict=True) if key)
        if not foreground:
            continue
        hit,identity = foreground[-1]
        # Learn one definite reference shape. Keep unannotated candidates out of the fit.
        if hit<=pixels.sum()*.5 or sum(n for n,_ in foreground[:-1])>hit*.25:
            continue
        patch = crop_roi(bounds,raster.shape)
        if patch is None:
            continue
        target = reference[patch]==identity
        if target.sum()<.95*reference_sizes[identity]:
            continue
        mask = raster[patch]==i
        resize = lambda p,method: cv2.resize(p,(GRID,GRID),interpolation=method)
        patch_rgb = np.stack((resize(gray[patch],cv2.INTER_LINEAR),
                              resize(np.rint(prediction[patch]*255).astype(np.uint8),cv2.INTER_LINEAR),
                              resize(mask.astype(np.uint8),cv2.INTER_NEAREST),
                              resize(target.astype(np.uint8),cv2.INTER_NEAREST)))
        if not patch_rgb[2].any() or not patch_rgb[3].any():
            continue
        batch.append(patch_rgb)
        candidates.append({'component':i,'reference':identity,'original_reference_coverage':hit/int(reference_sizes[identity]),
                           'bounds':[[s.start,s.stop] for s in patch],'cropped_reference_coverage':float(target.sum()/reference_sizes[identity])})
    return np.asarray(batch,dtype=np.uint8).reshape((-1,4,GRID,GRID)),candidates


def run(dataset,package,replay,guard,audit,output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    prior = read(replay/'s42/summary.json')
    lut_plan = read(replay/'s42/protocol.json')
    result = read(guard/'summary.json')
    split_plan = read(guard/'protocol.json')
    roi_evidence = read(audit)
    if (any(r['test_accessed'] for r in (prior,result,roi_evidence))
            or prior['protocol_sha256']!=digest(replay/'s42/protocol.json')
            or result['protocol_sha256']!=digest(guard/'protocol.json')
            or lut_plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只允许已登记训练集及既有开发证据')
    data = SegmentationDataset(dataset,'AR','train')
    sources = {row['uri']:row for row in data.rows}
    splits = split_plan['training_splits']
    if (set(splits)!={'fit','hold'} or sum(map(len,splits.values()))!=384
            or len(set(splits['fit']+splits['hold']))!=384 or not set(splits['fit']+splits['hold'])<=sources.keys()):
        raise ValueError('不能使用训练标签之外的资料生成局部样本')
    lut = lut_plan['display_luts'][lut_plan['arms'].index('contrast_stronger')]
    card = read(package/'model.json')
    frozen = {'code_sha256':digest(__file__),'manifest_sha256':digest(dataset/'manifest-hashes.json'),
              'model_weights_sha256':card['weights_sha256'],'development_replay_sha256':digest(replay/'s42/summary.json'),
              'training_split_sha256':digest(guard/'protocol.json'),'roi_audit_sha256':digest(audit),
              'crop_grid':GRID,'margin_native_pixels':MARGIN,'max_crop_native_pixels':MAX_CROP,
              'channels':['original_gray','enhanced_probability_x255','candidate_mask','reference_instance_mask'],
              'split':'train','test_accessed':False,'deployed':False}
    protocol = output/'protocol.json'
    if protocol.exists() and read(protocol)!=frozen:
        raise ValueError('局部训练资料身份变化，另建版本')
    atomic_json(protocol,frozen)
    identity = digest(protocol)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    receipts = {}
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        model,verified = load_model(package)
        if verified['id']!='AR-A0-s42' or verified['weights_sha256']!=card['weights_sha256']:
            raise ValueError('必须使用冻结的候选生成权重')
        monitor = Resources('cuda')
        for partition,uris in splits.items():
            res = []
            receipts[partition] = res
            for i,uri in enumerate(uris,1):
                if (output/'PAUSE').exists():
                    atomic_json(output/'progress.json',{'state':'paused','partition':partition,'processed':i-1,'updated_utc':now()})
                    return
                dest = output/partition/f'{i:04}.npz'
                note = dest.with_suffix('.json')
                record = read(note)
                if record:
                    if record['uri']!=uri or record['protocol_sha256']!=identity or record['sha256']!=digest(dest):
                        raise ValueError('局部训练产物身份改变')
                else:
                    source = sources[uri]
                    with Image.open(data.source(uri)) as file:
                        gray = file.convert('L')
                    p = predict(model,gray.point(lut),verified['config']['size'],'cuda')
                    gt = np.load(data.source(source['mask_uri']),allow_pickle=False)
                    pixels,items = generate(np.asarray(gray),p,gt,kernel)
                    commit(dest,lambda stream:np.savez_compressed(stream,pixels=pixels))
                    record = {'uri':uri,'date':source['date'],'file':dest.name,'examples':items,
                              'protocol_sha256':identity,'sha256':digest(dest)}
                    atomic_json(note,record)
                res.append(record)
                if i%16==0 or i==len(uris):
                    monitor.sample()
                    atomic_json(output/'progress.json',{'state':'generating','partition':partition,'processed':i,
                                'total':len(uris),'updated_utc':now()})
        usage = monitor.sample()
    atomic_json(output/'inventory.json',receipts)
    outcomes = {}
    for partition,image_rows in receipts.items():
        crops = [example for row in image_rows for example in row['examples']]
        outcomes[partition] = {'images':len(image_rows),'crops':len(crops),
                               'partially_covered':sum(r['original_reference_coverage']<.75 for r in crops)}
    report = {'state':'completed','partitions':outcomes,'protocol_sha256':identity,'inventory_sha256':digest(output/'inventory.json'),
              'resource':usage,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','replay','guard','audit','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    args = parser.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
