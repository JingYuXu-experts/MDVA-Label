"""Learn only missing boundary pixels around existing AR candidates."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import joblib
import numpy as np
from PIL import Image
from scipy.ndimage import distance_transform_edt,find_objects,gaussian_filter,label
from sklearn.ensemble import HistGradientBoostingClassifier
from threadpoolctl import threadpool_limits
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS,gate,matched_ids
from .ar_roi_corpus import GRID,crop_roi
from .ar_roi_evaluate import adopt,inputs
from .ar_weak_contrast_replay import ROOT,predict
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


ARMS = {'geometry':5,'magnetogram':8}
CUTOFFS = (.50,.60,.70,.80,.90,.95)
DISTANCE = 32
SEED = 17


def features(patch,native_side):
    gray = patch[0].astype(np.float32)-127.5
    probability = patch[1].astype(np.float32)/255.
    seed = patch[2]>0
    distance = distance_transform_edt(~seed).astype(np.float32)*native_side/GRID
    area = np.count_nonzero(seed)*(native_side/GRID)**2
    eligible = (distance>0)&(distance<=DISTANCE)
    eligible[:2] = eligible[-2:] = False
    eligible[:,:2] = eligible[:,-2:] = False
    raw = (probability,gaussian_filter(probability,2),gaussian_filter(probability,5),distance/DISTANCE,
           np.full(seed.shape,np.log1p(area),dtype=np.float32),np.abs(gray)/127.5,
           gaussian_filter(np.abs(gray),2)/127.5,np.abs(gray-gaussian_filter(gray,4))/127.5)
    return eligible,np.stack([m[eligible] for m in raw],axis=1)


def samples(corpus,inventory,partition):
    for record in inventory[partition]:
        path = corpus/partition/record['file']
        if digest(path)!=record['sha256']:
            raise ValueError('局部样本指纹改变')
        with np.load(path,allow_pickle=False) as store:
            items = store['pixels']
        if items.shape!=(len(record['examples']),4,GRID,GRID):
            raise ValueError('局部样本尺寸不符')
        for patch,example in zip(items,record['examples'],strict=True):
            y0,y1 = example['bounds'][0]
            yield patch,y1-y0,example['original_reference_coverage']<.75


def connected_support(seed,allowed):
    raster,_ = label(allowed|seed)
    selected = np.unique(raster[seed])
    selected = selected[selected>0]
    return seed | (allowed & np.isin(raster,selected))


def matches(mask,target):
    overlap = np.count_nonzero(mask&target)
    return overlap>=.75*target.sum() and overlap>=.50*mask.sum()


def learn(corpus,inventory):
    rng = np.random.default_rng(SEED)
    x,y,w = [],[],[]
    for patch,side,hard in samples(corpus,inventory,'fit'):
        valid,selectors = features(patch,side)
        truth = patch[3][valid]>0
        for value in (False,True):
            idx = np.flatnonzero(truth==value)
            choice = rng.choice(idx,size=min(len(idx),256),replace=False)
            x.append(selectors[choice])
            y.append(truth[choice])
            w.extend([2. if hard else 1.]*len(choice))
    matrix,labels = np.concatenate(x),np.concatenate(y)
    if len(set(labels))!=2:
        raise ValueError('局部补全样本的正负像素不足')
    models = {arm:HistGradientBoostingClassifier(max_iter=65,max_leaf_nodes=15,learning_rate=.1,
                      l2_regularization=.5,early_stopping=False,random_state=SEED).fit(matrix[:,:cols],labels,sample_weight=w)
              for arm,cols in ARMS.items()}
    counts = {arm:{cut:Counter() for cut in CUTOFFS} for arm in ARMS}
    for patch,side,_ in samples(corpus,inventory,'hold'):
        valid,selectors = features(patch,side)
        seed,target = patch[2]>0,patch[3]>0
        before = matches(seed,target)
        for arm,cols in ARMS.items():
            if not len(selectors):
                continue
            scores = models[arm].predict_proba(selectors[:,:cols])[:,1]
            for cutoff,tally in counts[arm].items():
                support = np.zeros(seed.shape,dtype=bool)
                support[valid] = scores>=cutoff
                expanded = connected_support(seed,support)
                after = matches(expanded if expanded.sum()<=3*seed.sum() else seed,target)
                tally.update({'gained':int(after and not before),'lost':int(before and not after)})
    decisions = {}
    for arm,grid in counts.items():
        safe = [(tally['gained'],cut) for cut,tally in grid.items() if not tally['lost'] and tally['gained']]
        decisions[arm] = {'cutoff':max(safe)[1] if safe else None,
                          'held_training_grid':{str(c):dict(s) for c,s in grid.items()}}
    return models,decisions,{'training_pixels':len(labels),'positive_pixels':int(labels.sum())}


def grow(gray,probability,base,model,arm,cutoff):
    if cutoff is None:
        return base,{'no_holdout_rule':int(label(base)[1])}
    initial,_ = label(base)
    result = initial.copy()
    changes = Counter()
    for i,bounds in enumerate(find_objects(initial),1):
        roi = crop_roi(bounds,initial.shape)
        if roi is None:
            changes['crop_not_supported'] += 1
            continue
        seed = initial[roi]==i
        patch = inputs(gray[roi],probability[roi],seed)
        valid,values = features(patch,seed.shape[0])
        if not len(values):
            changes['empty_feature_set'] += 1
            continue
        score = np.zeros((GRID,GRID),dtype=np.float32)
        score[valid] = model.predict_proba(values[:,:ARMS[arm]])[:,1]
        h,w = seed.shape
        # Exact native anchor pixels stay present after interpolation.
        addition = cv2.resize(score,(w,h),interpolation=cv2.INTER_LINEAR)>=cutoff
        addition[0] = addition[-1] = False
        addition[:,0] = addition[:,-1] = False
        proposal = connected_support(seed,addition)
        changes[adopt(result,roi,i,seed,proposal)] += 1
    return result>0,dict(changes)


def run(dataset,package,corpus,replay,extent,output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    previous,origin = (read(replay/'s42'/name) for name in ('summary.json','protocol.json'))
    receipt = read(corpus/'summary.json')
    comparison = read(extent/'summary.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (previous,receipt,comparison))
            or receipt['inventory_sha256']!=digest(corpus/'inventory.json')
            or receipt['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['split']!='train'
            or previous['protocol_sha256']!=digest(replay/'s42/protocol.json')
            or previous['rows_sha256']!=digest(replay/'s42/rows.json')
            or origin['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('补全拟合只使用冻结训练分区')
    data = SegmentationDataset(dataset,'AR','validation')
    baseline = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'s42/rows.json')}
    if len(data)!=276 or baseline.keys()!={r['uri'] for r in data.rows}:
        raise ValueError('区域补全比较仅使用旧开发样本')
    protocol = {'code_sha256':digest(__file__),'corpus_sha256':digest(corpus/'summary.json'),
                'baseline_sha256':digest(replay/'s42/summary.json'),'extent_sha256':digest(extent/'summary.json'),
                'arms':ARMS,'cutoffs':list(CUTOFFS),'distance':DISTANCE,'seed':SEED,
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('局部补全拟合身份变化')
    atomic_json(plan,protocol)
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    def progress(state,**payload):
        atomic_json(output/'progress.json',{'state':state,'updated_utc':now(),**payload})
    progress('fitting')
    rows = []
    with threadpool_limits(limits=4):
        models,chosen,info = learn(corpus,read(corpus/'inventory.json'))
        trained = output/'local-grow.joblib'
        commit(trained,lambda stream:joblib.dump(models,stream))
        atomic_json(output/'fit.json',{'choices':chosen,'weights_sha256':digest(trained),**info})
        with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
            detector,card = load_model(package)
            expected_weights = read(corpus/'protocol.json')['model_weights_sha256']
            if card['weights_sha256']!=expected_weights:
                raise ValueError('生成种子区域的权重发生变化')
            monitor = Resources('cuda')
            for i,item in enumerate(data.rows,1):
                if (output/'PAUSE').exists():
                    progress('paused',evaluated=i-1,total=len(data))
                    return
                uri = item['uri']
                with Image.open(data.source(uri)) as file:
                    gray = file.convert('L')
                q = predict(detector,gray.point(lut),card['config']['size'],'cuda')
                base = regions(q,kernel)
                ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
                before = pair_regions(base,ref,'AR')
                if before!=baseline[uri]:
                    raise ValueError('增强图基线无法复算')
                cases = {}
                for arm,model in models.items():
                    mask,actions = grow(np.asarray(gray),q,base,model,arm,chosen[arm]['cutoff'])
                    score = pair_regions(mask,ref,'AR')
                    if score['candidates']!=before['candidates'] or np.any(base & ~mask):
                        raise ValueError('只允许在原轮廓上增补，禁止错并或擦除')
                    new,old = matched_ids(score),matched_ids(before)
                    cases[arm] = {'score':score,'gained':sorted(new-old),'lost':sorted(old-new),'actions':actions}
                rows.append({'uri':uri,'date':item['date'],'arms':cases})
                if i%16==0 or i==len(data):
                    monitor.sample()
                    progress('evaluating',evaluated=i,total=len(data))
            usage = monitor.sample()
    control = totals(list(baseline.values()))
    best_previous = comparison['results']['enhanced_support']['score']
    result = {}
    for arm in ARMS:
        parts = [r['arms'][arm] for r in rows]
        score = totals([r['score'] for r in parts])
        actions = Counter()
        for part in parts:
            actions.update(part['actions'])
        result[arm] = {'score':score,'passes_gate':gate(control,score),'passes_extent_gate':gate(best_previous,score),
                       'gained':sum(len(r['gained']) for r in parts),'lost':sum(len(r['lost']) for r in parts),'actions':dict(actions)}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','protocol_sha256':digest(plan),'baseline':control,'results':result,'fit':chosen,
              'fit_sha256':digest(output/'fit.json'),'rows_sha256':digest(output/'rows.json'),'resource':usage,
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    progress('completed')
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','corpus','replay','extent','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
