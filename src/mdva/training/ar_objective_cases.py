"""Render exact recovered AR cases with the two completed paired checkpoints."""

from __future__ import annotations

import argparse
from html import escape
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS
from .ar_targeted_training import validate_result
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


def outline(frame,mask,color):
    contours,_ = cv2.findContours(mask.astype(np.uint8),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(frame,contours,-1,color,1)


def illustration(gray,target,control,proposed):
    y,x = np.nonzero(target)
    pad = max(20,int(max(np.ptp(y),np.ptp(x))/2))
    bounds = (slice(max(0,int(y.min())-pad),min(gray.shape[0],int(y.max())+pad+1)),
              slice(max(0,int(x.min())-pad),min(gray.shape[1],int(x.max())+pad+1)))
    base = np.repeat(gray[bounds][...,None],3,axis=-1)
    control_view = base.copy()
    proposed_view = base.copy()
    for view,result in ((control_view,control),(proposed_view,proposed)):
        outline(view,target[bounds],(44,235,241))
        outline(view,result[bounds],(255,171,49))
    visual = Image.fromarray(np.concatenate((base,control_view,proposed_view),axis=1))
    tile = base.shape[1]
    shrink = max(1,min(5,320//tile))
    visual = visual.resize((visual.width*shrink,visual.height*shrink),Image.Resampling.NEAREST)
    out = Image.new('RGB',(visual.width,visual.height+22),(20,28,41))
    out.paste(visual,(0,22))
    draw = ImageDraw.Draw(out)
    for i,label in enumerate(('HMI','CONTROL','REGION LOSS')):
        draw.text((8+i*tile*shrink,5),label,fill=(236,242,255))
    return out


def run(dataset,training,archive,package,output):
    configure_environment()
    cv2.setNumThreads(1)
    evidence = read(training/'summary.json')
    source = read(archive/'s42/protocol.json')
    if (evidence['state']!='completed' or evidence['test_accessed']
            or evidence['paired_sha256']!=digest(training/'paired.json')
            or evidence['protocol_sha256']!=digest(training/'protocol.json')
            or source['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise RuntimeError('只接受旧开发对照及已完成的配对结果')
    cohort = SegmentationDataset(dataset,'AR','validation')
    available = {r['uri']:r for r in cohort.rows}
    score_lookup,models = [],[]
    torch.cuda.set_per_process_memory_fraction(.73)
    for arm in ('pixel_boundary','instance_coverage'):
        folder = training/arm
        validate_result(folder,evidence['results'][arm]['development'])
        weights = load_checkpoint(folder/'last.pt')
        if weights['identity']!=read(folder/'identity.json'):
            raise ValueError('配对检查点身份不符')
        model,card = load_model(package,device='cpu')
        model.load_state_dict(weights['model'])
        models.append(model.cuda().eval())
        score_lookup.append({r['uri']:r['score'] for r in read(folder/'development-rows.json')})
    lut = source['display_luts'][source['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    cards,rows = [],[]
    for record in read(training/'paired.json'):
        if not record['complete_recovered']:
            continue
        uri = record['uri']
        item = available[uri]
        with Image.open(cohort.source(uri)) as image:
            raw = image.convert('L')
        target = np.load(cohort.source(item['mask_uri']),allow_pickle=False)
        with torch.inference_mode():
            masks = [regions(predict(m,raw.point(lut),card['config']['size'],'cuda'),kernel) for m in models]
        scores = [pair_regions(mask,target,'AR') for mask in masks]
        if any(current!=lookup[uri] for current,lookup in zip(scores,score_lookup,strict=True)):
            raise ValueError('图集推理没有精确复现配对结果')
        recovered = {r['reference']:r for r in scores[1]['matching_regions']}
        for identity in record['complete_recovered']:
            identifier = f'ar-{len(rows)+1:02d}'
            picture = illustration(np.asarray(raw),target==identity,*masks)
            image = output/'images'/(identifier+'.png')
            commit(image,lambda stream:picture.save(stream,format='PNG'))
            item_scores = recovered[identity]
            cards.append(f'<article><h2>{identifier} · {escape(item["date"])} · 人工实例 {identity}</h2>'
                         f'<p>新模型覆盖参考 {item_scores["reference_coverage"]:.1%}，候选落在参考内 {item_scores["candidate_coverage"]:.1%}。</p>'
                         f'<img src="images/{identifier}.png" alt="原始磁图、对照组、新模型"></article>')
            rows.append({'id':identifier,'uri':uri,'reference':identity,'score':item_scores,'image_sha256':digest(image)})
    if len(rows)!=evidence['paired']['complete_recovered']:
        raise ValueError('找回案例图集中数量不一致')
    text = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>AR 完全漏检找回案例</title><style>body{font:16px/1.6 system-ui;background:#111929;color:#eef3fa;max-width:1100px;'
            'margin:28px auto;padding:0 16px}article{padding:15px;margin:18px 0;border-radius:8px;background:#1c2b40}'
            'img{max-width:100%;height:auto;display:block}h2{font-size:18px}</style><h1>AR 完全漏检找回案例</h1>'
            '<p>从左到右是原始磁图、同预算像素边界对照、逐活动区训练。青线是人工参考，橙线是预测。'
            '此页只查看预登记漏检的恢复情况。全部得分与未匹配候选另见配对报告。</p>'+''.join(cards))
    html = output/'完全漏检找回案例.html'
    commit(html,lambda stream:stream.write(text.encode('utf-8')))
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','cases':len(rows),'training_sha256':digest(training/'summary.json'),
              'gallery_sha256':digest(html),'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','training','archive','package','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(args)),flush=True)
