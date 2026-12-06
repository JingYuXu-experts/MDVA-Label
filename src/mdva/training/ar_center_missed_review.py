"""Build a review packet for every region that all three archived predictions miss completely."""

from __future__ import annotations

import argparse
from collections import Counter
from html import escape
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .ar_fits_display_bridge import allocate
from .ar_instance_center import ellipse
from .ar_missed_field_audit import field_stats, nearby_controls, summarize
from .ar_three_view_select import as_mask, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .journal import read
from .runtime import digest, exclusive, now, output_path


def evidence_image(gray, known, predicted, ideal, bounds, filename):
    source = np.repeat(gray[bounds][...,None],3,axis=-1)
    annotation = source.copy()
    for mask,color in ((predicted,(255,175,65)),(ideal,(240,105,235)),(known,(32,233,235))):
        contours,_ = cv2.findContours(mask[bounds].astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(annotation, contours, -1, color, 1)
    image = Image.fromarray(np.concatenate((source,annotation),axis=1))
    factor = max(1,min(4,440//source.shape[1]))
    image = image.resize((image.width*factor,image.height*factor),Image.Resampling.NEAREST)
    commit(filename,lambda stream:image.save(stream,format='PNG'))


def run(dataset,corpus,diagnosis,physical,controls,output):
    cv2.setNumThreads(1)
    summary,arch = read(diagnosis/'summary.json'),read(corpus/'summary.json')
    if (any(p['test_accessed'] or p['state']!='completed' for p in (summary,arch))
            or summary['geometry_sha256']!=digest(diagnosis/'geometry.json')
            or arch['rows_sha256']['development']!=digest(corpus/'development.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('开发图与诊断资料身份不一致')
    sources,receipts = allocate(physical)
    comparator = read(controls/'summary.json')
    if (comparator['test_accessed'] or comparator['rows_sha256']!=digest(controls/'rows.json')
            or read(controls/'protocol.json')['archive_receipts']!=receipts):
        raise ValueError('配对对照资料身份不一致')
    archive = {row['uri']:row for row in read(corpus/'development.json')}
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    output.joinpath('images').mkdir(parents=True,exist_ok=True)
    cases, cards = [], []
    for image in read(diagnosis/'geometry.json'):
        targets = [r for r in image['regions'] if r['three_weight_miss']=='no_pixel_overlap']
        if not targets:
            continue
        uri = image['uri']
        item = archive[uri]
        predicted = as_mask(prepare(corpus/'development'/item['file'],item))
        reference = np.load(data.source(known[uri]['mask_uri']),allow_pickle=False)
        with Image.open(data.source(uri)) as source:
            gray = np.asarray(source.convert('L'))
        paired = sources['validation'].get(uri)
        field = None
        if paired:
            path = paired['folder']/'aligned-los.npy'
            if (paired['quality']!=0 or paired['units']!='Gauss' or paired['field']!='B_LOS'
                    or paired['array_sha256']!=digest(path)):
                raise ValueError('同刻原始磁图身份不符')
            field = np.load(path,allow_pickle=False)
            if field.shape!=gray.shape:
                raise ValueError('同刻磁图未对齐')
        for target in targets:
            x0,y0,x1,y1 = target['bbox_xyxy']
            annotation = reference==target['reference']
            if annotation.sum()!=target['area'] or np.any(annotation&predicted):
                raise ValueError('复核目标未复现完全漏检')
            bounds = (slice(y0,y1),slice(x0,x1))
            magnetic = field_stats(field,annotation[bounds],bounds)
            ideal = np.zeros_like(annotation)
            ideal_shape = ellipse((x0+x1)/2,(y0+y1)/2,x1-x0,y1-y0)
            if ideal_shape:
                window,mask = ideal_shape
                ideal[window] = mask
            margin = max(32, (max(x1-x0,y1-y0)+1)//2)
            crop = (slice(max(0,y0-margin),min(gray.shape[0],y1+margin)),
                    slice(max(0,x0-margin),min(gray.shape[1],x1+margin)))
            case_id = f'miss-{len(cases)+1:02d}'
            file = output/'images'/(case_id+'.png')
            evidence_image(gray,annotation,predicted,ideal,crop,file)
            cases.append({'id':case_id,'date':image['date'],'uri':uri,'reference':target['reference'],
                          'field':magnetic,'field_sha256':paired['array_sha256'] if paired else None,
                          'image_sha256':digest(file),'review_state':'awaiting_independent_review'})
            measurement = (f"区域内磁场绝对值 P95 为 {magnetic['absolute_p95_gauss']:.1f} G"
                           if magnetic['state']=='measured' else '缺少可比较的同刻原始磁场')
            cards.append(f'<article><h2>{case_id} · {escape(image["date"])} · 人工区域 {target["reference"]}</h2>'
                         f'<p>{measurement}。原始标注区域与三组模型候选零像素重叠。</p>'
                         f'<img loading="lazy" src="images/{case_id}.png" alt="左侧原图，右侧同一局部的轮廓对照"></article>')
    if len(cases)!=summary['groups']['no_pixel_overlap']['references']:
        raise ValueError('漏检复核清单不完整')
    html = ('<!doctype html><html lang="zh-CN"><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>AR 完全漏检复核</title><style>body{max-width:960px;margin:30px auto;padding:0 18px;'
            'font:16px/1.65 system-ui;color:#e5edf9;background:#101828}h2{font-size:18px}article{margin:28px 0;'
            'padding:16px;background:#1e2a3b;border-radius:8px}img{max-width:100%;height:auto;display:block}</style>'
            '<h1>AR 完全漏检复核</h1><p>每张图左侧为原始显示磁图，右侧为同一区域。蓝色为人工参考，'
            '橙色为三个模型的候选并集，紫色为利用人工位置绘出的几何对照。紫色线只用于判断轮廓是否合理，'
            '模型不会生成它。同刻磁场数值供定位异常，需结合独立观测和活动区记录复核。</p>'
            +''.join(cards))
    report = output/'完全漏检复核.html'
    commit(report,lambda stream:stream.write(html.encode('utf-8')))
    atomic_json(output/'cases.json',cases)
    measured = [{**r['field'],'uri':r['uri'],'case_id':r['id']} for r in cases if r['field']['state']=='measured']
    earlier = read(controls/'rows.json')['groups']
    pairs = {name:nearby_controls(measured,[r for r in earlier[name] if r['state']=='measured'])
             for name in ('matched_references','outside_candidates')}
    comparison = {name:{'pairs':len(matches),'same_image':sum(r['miss']['uri']==r['control']['uri'] for r in matches),
                        **{key:summarize([r[key] for r in matches]) for key in ('miss','control')}}
                  for name,matches in pairs.items()}
    atomic_json(output/'controls.json',pairs)
    result = {'state':'completed','cases':len(cases),'field_states':dict(Counter(r['field']['state'] for r in cases)),
              'field_summary':summarize(measured),'field_controls':comparison,'controls_sha256':digest(output/'controls.json'),
              'controls_scope':'Old development geometry-matched controls. Outside-reference candidates may be genuine solar structures.',
              'cases_sha256':digest(output/'cases.json'),'geometry_sha256':summary['geometry_sha256'],
              'source_receipts':receipts,'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','diagnosis','physical','controls','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
