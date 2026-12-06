"""Evaluate trained local AR refiners without changing candidate identity or count."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation,find_objects,label
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS,gate,matched_ids
from .ar_roi_corpus import GRID,crop_roi
from .ar_roi_train import ARMS,BATCH,network,tensor_inputs
from .ar_weak_contrast_replay import ROOT,predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


def inputs(gray,probability,seed):
    return np.stack((cv2.resize(gray,(GRID,GRID),interpolation=cv2.INTER_LINEAR),
                     cv2.resize(np.rint(probability*255).astype(np.uint8),(GRID,GRID),interpolation=cv2.INTER_LINEAR),
                     cv2.resize(seed.astype(np.uint8),(GRID,GRID),interpolation=cv2.INTER_NEAREST),
                     np.zeros((GRID,GRID),dtype=np.uint8)))


def adopt(result,box,identity,seed,proposal):
    # A new outline must remain attached to this candidate and separate from its neighbours.
    components,count = label(proposal)
    if not count:
        return 'empty'
    hit = np.bincount(components[seed],minlength=count+1)
    hit[0] = 0
    chosen = int(hit.argmax())
    shaped = components==chosen
    area = int(seed.sum())
    new_area = int(shaped.sum())
    if not chosen or hit[chosen]<.75*area or new_area>3*area or hit[chosen]<.25*new_area:
        return 'weak_anchor_or_large_change'
    previous = result[box]
    nearby = previous[binary_dilation(shaped)]
    if np.any((nearby>0)&(nearby!=identity)):
        return 'would_touch_neighbor'
    if np.array_equal(seed,shaped):
        return 'identical'
    previous[previous==identity] = 0
    previous[shaped] = identity
    return 'adapted'


def refine(gray,q,base,model,arm):
    initial,_ = label(base)
    raster = initial.copy()
    choices,patches = [],[]
    actions = Counter()
    for identity,bounds in enumerate(find_objects(initial),1):
        box = crop_roi(bounds,initial.shape)
        if box is None:
            actions['crop_not_supported'] += 1
            continue
        seed = initial[box]==identity
        choices.append((identity,box,seed))
        patches.append(inputs(gray[box],q[box],seed))
    for start in range(0,len(choices),BATCH):
        x,_ = tensor_inputs(torch.from_numpy(np.stack(patches[start:start+BATCH])),arm)
        with torch.autocast('cuda',dtype=torch.bfloat16):
            logits = model(x)
        if not torch.isfinite(logits).all():
            raise ValueError('轮廓候选包含非有限输出')
        scores = logits.float().sigmoid().cpu().numpy()[:,0]
        for score,(identity,box,seed) in zip(scores,choices[start:start+BATCH],strict=True):
            h,w = seed.shape
            mask = cv2.resize(score,(w,h),interpolation=cv2.INTER_LINEAR)>=.5
            # A contour touching a crop edge cannot be verified to be separate outside the window.
            if mask[0].any() or mask[-1].any() or mask[:,0].any() or mask[:,-1].any():
                actions['crop_boundary'] += 1
                continue
            actions[adopt(raster,box,identity,seed,mask)] += 1
    return raster>0,actions


def run(dataset,package,replay,extent,audit,study):
    configure_environment()
    cv2.setNumThreads(1)
    study = output_path(study,dataset)
    training = read(study/'training.json')
    previous,plan = (read(replay/'s42'/name) for name in ('summary.json','protocol.json'))
    other = read(extent/'summary.json')
    geometry = read(audit)
    quiet = read(replay/'quiet/summary.json')
    if (any(r['test_accessed'] for r in (training,previous,other,geometry,quiet)) or training['state']!='trained'
            or training['protocol_sha256']!=digest(study/'protocol.json')
            or previous['rows_sha256']!=digest(replay/'s42/rows.json')
            or previous['protocol_sha256']!=digest(replay/'s42/protocol.json')
            or other['rows_sha256']!=digest(extent/'rows.json')
            or geometry['rows_sha256']!=digest(audit.with_name('roi-audit-rows.json'))
            or quiet['rows_sha256']!=digest(replay/'quiet/rows.json')
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('局部轮廓证据、训练协议或样本身份变化')
    baseline = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'s42/rows.json')}
    eligible = {}
    for case in read(audit.with_name('roi-audit-rows.json')):
        eligible.setdefault(case['uri'],set()).update(ref['reference'] for ref in case['possible'])
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or baseline.keys()!={r['uri'] for r in data.rows}:
        raise ValueError('只允许原来的276张开发图')
    screening = read(replay/'quiet/rows.json')
    if len(screening)!=27:
        raise ValueError('仅允许原历史宁静期筛查图')
    protocol = {'code_sha256':digest(__file__),'training_sha256':digest(study/'training.json'),
                'baseline_sha256':digest(replay/'s42/summary.json'),'other_sha256':digest(extent/'summary.json'),
                'audit_sha256':digest(audit),'quiet_sha256':digest(replay/'quiet/summary.json'),
                'crop_rule':'fixed padded local window; retain >=75% of seed; at most triple seed area; refuse joins',
                'threshold':.5,'test_accessed':False,'deployed':False}
    frozen = study/'evaluation-protocol.json'
    if frozen.exists() and read(frozen)!=protocol:
        raise ValueError('复算协议已改变，使用新版本')
    atomic_json(frozen,protocol)
    protocol_sha = digest(frozen)
    lut = plan['display_luts'][plan['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows,quiet_rows = [],[]
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.reset_peak_memory_stats()
        warm,card = load_model(package)
        if card['id']!='AR-A0-s42' or card['weights_sha256']!=quiet['package_sha256']:
            raise ValueError('候选生成权重身份变化')
        models = {}
        for arm in ARMS:
            path = study/arm/'last.pt'
            if digest(path)!=training['results'][arm]['last_checkpoint_sha256']:
                raise ValueError('末轮权重身份变化')
            saved = torch.load(path,map_location='cpu',weights_only=True)
            if saved['arm']!=arm or saved['protocol_sha256']!=training['protocol_sha256']:
                raise ValueError('局部权重不属于当前比较')
            model = network()
            model.load_state_dict(saved['model'])
            models[arm] = model.eval().cuda()
        size = card['config']['size']
        monitor = Resources('cuda')
        for i,item in enumerate(data.rows,1):
            if (study/'PAUSE').exists():
                paused = {'state':'paused','evaluated':i-1,'total':len(data),'updated_utc':now()}
                atomic_json(study/'evaluation-progress.json',paused)
                return paused
            uri = item['uri']
            saved = study/'partial-evaluation'/f'{i:04}.json'
            record = read(saved)
            if record:
                if record['protocol_sha256']!=protocol_sha or record['uri']!=uri:
                    raise ValueError('局部结果缓存身份变化')
                rows.append(record)
                continue
            with Image.open(data.source(uri)) as image:
                gray = image.convert('L')
            probability = predict(warm,gray.point(lut),size,'cuda')
            pixels = np.asarray(gray)
            base = regions(probability,kernel)
            ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
            before = pair_regions(base,ref,'AR')
            if before!=baseline[uri]:
                raise ValueError('无法复现增强图基线')
            old = matched_ids(before)
            outcomes = {}
            for arm,model in models.items():
                mask,actions = refine(pixels,probability,base,model,arm)
                score = pair_regions(mask,ref,'AR')
                if score['candidates']!=before['candidates']:
                    raise ValueError('局部轮廓变换改变了候选数量')
                new = matched_ids(score)
                outcomes[arm] = {'score':score,'actions':dict(actions),'gained':sorted(new-old),'lost':sorted(old-new),
                                 'previously_undercovered':sorted((new-old)&eligible.get(uri,set()))}
            record = {'uri':uri,'date':item['date'],'protocol_sha256':protocol_sha,'arms':outcomes}
            atomic_json(saved,record)
            rows.append(record)
            if i%16==0 or i==len(data):
                monitor.sample()
                atomic_json(study/'evaluation-progress.json',{'state':'evaluating','evaluated':i,
                            'total':len(data),'updated_utc':now()})
        for item in screening:
            file = data.source(item['uri'])
            if digest(file)!=item['image_sha256']:
                raise ValueError('宁静校验图像身份变化')
            with Image.open(file) as image:
                gray = image.convert('L')
            p = predict(warm,gray.point(lut),size,'cuda')
            base = regions(p,kernel)
            counts = {}
            for arm,model in models.items():
                mask,changes = refine(np.asarray(gray),p,base,model,arm)
                counts[arm] = {'proposals':label(mask)[1],'actions':dict(changes)}
                if counts[arm]['proposals']!=item['enhanced_candidates']:
                    raise ValueError('宁静样本候选数不应被局部形状变更改变')
            quiet_rows.append({'date':item['date'],'arms':counts})
        usage = monitor.sample()
    results = {}
    starting = totals(list(baseline.values()))
    extent_score = other['results']['enhanced_support']['score']
    for arm in ARMS:
        outcomes = [r['arms'][arm] for r in rows]
        result = totals([r['score'] for r in outcomes])
        actions = Counter()
        for item in outcomes:
            actions.update(item['actions'])
        results[arm] = {'score':result,'passes_gate':gate(starting,result),'passes_extent_gate':gate(extent_score,result),
                        'actions':dict(actions),'quiet_candidate_images':sum(r['arms'][arm]['proposals']>0 for r in quiet_rows),
                        **{k:sum(len(r[k]) for r in outcomes) for k in ('gained','lost','previously_undercovered')}}
    atomic_json(study/'evaluation-rows.json',rows)
    atomic_json(study/'quiet-rows.json',quiet_rows)
    report = {'state':'completed','baseline':starting,'results':results,'resource':usage,'quiet_images':len(quiet_rows),
              'protocol_sha256':protocol_sha,'rows_sha256':digest(study/'evaluation-rows.json'),
              'quiet_rows_sha256':digest(study/'quiet-rows.json'),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(study/'summary.json',report)
    atomic_json(study/'evaluation-progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','replay','extent','audit','study'):
        p.add_argument('--'+name,required=True,type=Path)
    a = p.parse_args()
    target = output_path(a.study,a.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(a)),flush=True)
        except Exception as error:
            atomic_json(target/'evaluation-progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
