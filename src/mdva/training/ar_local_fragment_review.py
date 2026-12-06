"""Verify and show the local AR joins that changed a reference match."""

from __future__ import annotations

import argparse
from collections import Counter
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import label

from .ar_small_extent_guard_review import draw
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import digest, now, output_path


def cross_reference(raster, ref, action):
    mapped = []
    for number in action['identities']:
        area = ref[raster==number]
        tags,counts = np.unique(area[area>0],return_counts=True)
        mapping = [int(value) for value,count in zip(tags,counts,strict=True) if 2*count>=len(area)]
        mapped.append(mapping)
    return bool(all(mapped) and not set(mapped[0])&set(mapped[1]))


def gallery(rows):
    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>AR 局部碎片连接复核</title>',
            '<style>body{margin:2rem;background:#172432;color:#f1f5f9;font:16px system-ui}article{padding:1rem;background:#293e50;margin:1rem 0}img{display:block;max-width:100%;margin:1rem 0}</style>',
            '<h1>AR 局部碎片连接复核</h1><p>从左到右为原图、连接前、连接后。绿为该处参考范围，橙为预测像素。逐图结果按原生像素计算；图片是局部截图。</p>']
    names = {'distance':'按距离连接','prediction':'按模型分数连接','field':'加入配准磁场'}
    for row in rows:
        name = names[row['rule'].split(':')[0]]
        title = '找回' if row['event']=='gained' else '丢失'
        page.append(f'<article><h2>{escape(row["date"])} · {name} · {title}区域 {row["reference"]}</h2>'
                    f'<img src="{escape(row["asset"])}" alt="活动区连接前后对照"></article>')
    return '\n'.join(page)


def run(dataset,trial,output):
    completed,plan = read(trial/'summary.json'),read(trial/'protocol.json')
    if (completed['state']!='completed' or completed['test_accessed'] or plan['test_accessed']
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or completed['protocol_sha256']!=digest(trial/'protocol.json')
            or completed['development_sha256']!=digest(trial/'development.json')):
        raise ValueError('只能复核已运行的固定开发图连接')
    src = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in src.rows}
    cases = []
    joins,wrong = Counter(),Counter()
    for row in read(trial/'development.json'):
        if not row.get('geometry'):
            continue
        geometry = trial/row['geometry']
        if digest(geometry)!=row['geometry_sha256']:
            raise ValueError('连接前候选像素变化')
        with np.load(geometry,allow_pickle=False) as f:
            base = np.unpackbits(f['base'],axis=1).astype(bool)
        components,_ = label(base)
        uri = row['uri']
        ref = np.load(src.source(known[uri]['mask_uri']),allow_pickle=False)
        if pair_regions(base,ref,'AR')!=row['baseline']:
            raise ValueError('连接前候选无法逐像素复现')
        for rule,decision in row['arms'].items():
            if not decision['actions']:
                continue
            revised = base.copy()
            for action in decision['actions']:
                yy,xx = np.asarray(action['path']).T
                revised[yy,xx] = True
                joins.update([rule])
                if cross_reference(components,ref,action):
                    wrong.update([rule])
            if pair_regions(revised,ref,'AR')!=decision['score']:
                raise ValueError('连接后候选无法逐像素复现')
            if decision['gained'] or decision['lost']:
                with Image.open(src.source(uri)) as image:
                    gray = image.convert('L')
                for direction in ('gained','lost'):
                    for identifier in decision[direction]:
                        asset = output/'images'/f'{len(cases)+1:03}.png'
                        draw(gray,ref==identifier,base,revised,asset)
                        cases.append({'uri':uri,'date':row['date'],'rule':rule,'event':direction,'reference':identifier,
                                      'asset':asset.relative_to(output).as_posix(),'asset_sha256':digest(asset)})
    if any(joins[name]!=s['actions'] for name,s in completed['development'].items()):
        raise ValueError('连接复核未涵盖全部操作')
    if len(cases)!=sum(v['gained']+v['lost'] for v in completed['development'].values()):
        raise ValueError('连接复核未涵盖全部匹配变化')
    atomic_json(output/'cases.json',cases)
    page = output/'碎片连接前后对照.html'
    commit(page,lambda stream:stream.write(gallery(cases).encode('utf-8')))
    summary = {'state':'completed','cases':len(cases),'joins':dict(joins),
               'joins_with_distinct_reference_majorities':{k:wrong[k] for k in joins},
               'case_sha256':digest(output/'cases.json'),'gallery_sha256':digest(page),
               'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','trial','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
