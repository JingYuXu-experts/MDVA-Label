"""Render and measure each changed reference after the frozen AR replacement replay."""

from __future__ import annotations

import argparse
from collections import Counter
from html import escape
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_instance_guard import components, protect
from .ar_protected_merge import RADIUS
from .ar_small_extent_guard import Rule, checked_model, replacement_cache, replace
from .ar_three_view_select import as_mask, prepare
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_frozen
from .durable import atomic_json, commit
from .journal import read
from .recognition_approximate_audit import pair_regions
from .run_locations import run_folder
from .runtime import configure_environment, digest, exclusive, now, output_path


def measure(mask, reference):
    raster,count = label(mask)
    areas = np.bincount(raster.ravel(),minlength=count+1)
    overlap = np.bincount(raster[reference],minlength=count+1)
    matches = []
    for index in np.flatnonzero(overlap[1:])+1:
        recall = float(overlap[index]/reference.sum())
        precision = float(overlap[index]/areas[index])
        matches.append({'reference_coverage':recall,'candidate_coverage':precision,'candidate_area':int(areas[index]),
                        'eligible':recall>=.75 and precision>=.50})
    return sorted(matches,key=lambda r:(r['eligible'],r['reference_coverage'],r['candidate_coverage']),reverse=True)


def reason(matches):
    if not matches:
        return 'no_pixel_overlap'
    if any(r['eligible'] for r in matches):
        return 'region_competed_for_assignment'
    if matches[0]['reference_coverage']<.75:
        return 'reference_coverage_under_75'
    return 'candidate_coverage_under_50'


def draw(gray, truth, before, after, output):
    y,x = np.where(truth)
    top,bottom = max(0,int(y.min())-28),min(1024,int(y.max())+29)
    left,right = max(0,int(x.min())-28),min(1024,int(x.max())+29)
    window = np.s_[top:bottom,left:right]
    source = np.asarray(gray.crop((left,top,right,bottom)).convert('RGB'))
    height,width = source.shape[:2]
    canvas = Image.new('RGB',(3*width,height))
    original = Image.fromarray(source)
    ImageDraw.Draw(original).rectangle((int(x.min())-left,int(y.min())-top,int(x.max())-left,int(y.max())-top),
                                       outline=(49,211,132))
    canvas.paste(original,(0,0))
    for index,mask in enumerate((before,after),1):
        panel = source.copy()
        for tag,color in ((mask[window],(240,152,45)),(truth[window],(49,211,132))):
            panel[tag] = (.53*panel[tag]+.47*np.asarray(color)).astype(np.uint8)
        canvas.paste(Image.fromarray(panel),(index*width,0))
    canvas = canvas.resize((canvas.width*3,canvas.height*3),Image.Resampling.NEAREST)
    commit(output,lambda stream:canvas.save(stream,format='PNG'))


def gallery(rows):
    reasons = {'no_pixel_overlap':'没有重叠','region_competed_for_assignment':'与其他候选争夺同一匹配',
               'reference_coverage_under_75':'覆盖人工范围不足75%','candidate_coverage_under_50':'候选范围内符合人工区域的像素不足50%'}
    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>AR 小活动区替换结果</title>',
            '<style>body{margin:2rem;background:#172432;color:#f1f5f9;font:16px system-ui}article{padding:1rem;background:#293e50;margin:1rem 0}img{display:block;max-width:100%;margin:1rem 0}</style>',
            '<h1>AR 小活动区替换结果</h1><p>从左到右是原图、替换前、替换后。绿色为对应人工标注，橙色为预测。图像是对应参考区域局部，统计来自原图全尺寸。</p>']
    for item in rows:
        name = '小轮廓权重' if item['source']=='small_extent' else '原逐活动区权重'
        change = '找回' if item['change']=='gained' else '丢失'
        metrics = []
        for caption,part in (('替换前','before'),('替换后','after')):
            value = item[part][0] if item[part] else None
            metrics.append(f'{caption}覆盖人工区域 {value["reference_coverage"]:.1%}，对应候选纯度 {value["candidate_coverage"]:.1%}' if value else f'{caption}无重叠')
        text = ' · '.join([*metrics,reasons[item['changed_side_mismatch']]])
        page.append(f'<article><h2>{escape(name)} · {change} · {escape(item["date"])} · 区域 {item["reference"]}</h2>'
                    f'<p>{escape(text)}</p><img src="{escape(item["asset"])}" alt="区域轮廓替换前后对照"></article>')
    return '\n'.join(page)


@torch.inference_mode()
def run(dataset,experiment,previous,compact,corpus,archive,package,trial,output):
    configure_environment()
    cv2.setNumThreads(1)
    prepared = read(trial/'summary.json')
    plan = read(trial/'protocol.json')
    prior = read(previous/'summary.json')
    trained = read(compact/'summary.json')
    display = read(archive/'s42/protocol.json')
    record = read(corpus/'summary.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (prepared,prior,trained,record))
            or plan['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or prepared['protocol_sha256']!=digest(trial/'protocol.json')
            or prepared['development_sha256']!=digest(trial/'development.json')
            or plan['previous_sha256']!=digest(previous/'summary.json')
            or plan['compact_sha256']!=digest(compact/'summary.json')
            or record['rows_sha256']['development']!=digest(corpus/'development.json')
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=display['checkpoint_sha256']):
        raise ValueError('复核只能重放已冻结的开发实验')
    rules = []
    for row in prepared['policies'].values():
        model,cut,retention = row['rule'].split(':')
        rules.append(Rule(model,float(cut),float(retention)))
    index = {r['uri']:r for r in read(corpus/'development.json')}
    known = SegmentationDataset(dataset,'AR','validation')
    by_uri = {r['uri']:r for r in known.rows}
    baseline,config,state = load_frozen(experiment,MODELS[0],dataset)
    del state
    origin = prior['results']['instance_coverage']['development']
    old,old_card = checked_model(package,previous/'instance_coverage/last.pt',origin['checkpoint_sha256'],
                                 read(previous/'protocol.json')['epochs'])
    new,new_card = checked_model(package,compact/'small_extent/last.pt',
                                 trained['evaluated']['development']['result']['checkpoint_sha256'],
                                 read(compact/'protocol.json')['epochs'])
    lut = display['display_luts'][display['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    torch.cuda.set_per_process_memory_fraction(.73)
    for row in read(trial/'development.json'):
        if not any(x['gained'] or x['lost'] for x in row['arms'].values()):
            continue
        uri = row['uri']
        with Image.open(known.source(uri)) as image:
            gray = image.convert('L')
        feed = gray.point(lut)
        p = predict(baseline,feed,config['config']['size'],'cuda')
        q = predict(old,feed,old_card['config']['size'],'cuda')
        r = predict(new,feed,new_card['config']['size'],'cuda')
        cached = index[uri]
        originals = [a for a in prepare(corpus/'development'/cached['file'],cached) if a.view==0]
        reference = np.load(known.source(by_uri[uri]['mask_uri']),allow_pickle=False)
        anchors = protect(originals,components(regions(q,kernel)),p,extra=True)[0]
        base = as_mask(anchors)
        if pair_regions(base,reference,'AR')!=row['baseline']:
            raise ValueError('原轮廓未能精确重放')
        proposals = replacement_cache(anchors,{'instance_coverage':q,'small_extent':r},np.maximum(p,q))
        for rule in rules:
            verified = row['arms'][rule.key]
            if not verified['gained'] and not verified['lost']:
                continue
            chosen,actions = replace(anchors,proposals,rule)
            revised = as_mask(chosen)
            if actions!=verified['actions'] or pair_regions(revised,reference,'AR')!=verified['score']:
                raise ValueError('替换后候选的几何或匹配未能精确重放')
            for outcome in ('gained','lost'):
                for identifier in verified[outcome]:
                    region = reference==identifier
                    before,after = measure(base,region),measure(revised,region)
                    asset = output/'images'/f'{len(rows)+1:03}.png'
                    draw(gray,region,base,revised,asset)
                    rows.append({'uri':uri,'date':row['date'],'reference':identifier,'area':int(region.sum()),
                                 'source':rule.source,'change':outcome,'before':before,'after':after,
                                 'changed_side_mismatch':reason(before if outcome=='gained' else after),
                                 'asset':asset.relative_to(output).as_posix(),'asset_sha256':digest(asset)})
    expected = sum(s['gained']+s['lost'] for s in prepared['development'].values())
    if len(rows)!=expected:
        raise ValueError('逐图复核缺少变动项')
    atomic_json(output/'rows.json',rows)
    page = output/'小活动区轮廓替换前后对照.html'
    commit(page,lambda stream:stream.write(gallery(rows).encode('utf-8')))
    summary = {'state':'completed','cases':len(rows),'by_source':{
        source:{outcome:dict(Counter(r['changed_side_mismatch'] for r in rows
                                      if r['change']==outcome and r['source']==source)) for outcome in ('gained','lost')}
        for source in ('instance_coverage','small_extent')},
        'rows_sha256':digest(output/'rows.json'),'trial_sha256':digest(trial/'summary.json'),
        'gallery_sha256':digest(page),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','previous','compact','corpus','archive','package','trial','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'),exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(args)),flush=True)
