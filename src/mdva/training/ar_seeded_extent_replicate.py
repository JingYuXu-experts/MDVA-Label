"""Verify the frozen AR extent rule on the other two saved U-Net seeds."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np

from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_seeded_extent import seeded_growth
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


MODELS = ('AR-A0-s17','AR-A0-s2026')
THRESHOLD = .40


def run(dataset, diagnostic, prior, output):
    output = output_path(output,dataset)
    initial = read(prior/'summary.json')
    identity = read(diagnostic/'identity.json')
    path = diagnostic/'case-index.json'
    if (initial['test_accessed'] or identity['test_accessed'] or not initial['results'][str(THRESHOLD)]['passes_development_gate']
            or initial['rows_sha256']!=digest(prior/'rows.json') or initial['protocol_sha256']!=digest(prior/'protocol.json')):
        raise ValueError('复核须沿用先前通过推进门槛的旧开发配置')
    registered = SegmentationDataset(dataset,'AR','validation')
    rows_by_id = {r['uri']:r for r in registered.rows}
    index = {name:{} for name in MODELS}
    for record in read(path):
        if record['run_id'] in index and record['split']==record['diagnostic_subset']=='validation':
            index[record['run_id']][record['uri']] = record
    if len(rows_by_id)!=276 or any(items.keys()!=rows_by_id.keys() for items in index.values()):
        raise ValueError('所有模型必须覆盖相同开发样本')
    ids = {r['id']:r['checkpoint_sha256'] for r in identity['checkpoints']}
    protocol = {'source_report_sha256':digest(prior/'summary.json'),'training_manifest_sha256':digest(dataset/'manifest-hashes.json'),
                'diagnostic_index_sha256':digest(path),'recorded_checkpoints':{name:ids[name] for name in MODELS},
                'code_sha256':digest(__file__),'extent_code_sha256':digest(Path(__file__).with_name('ar_seeded_extent.py')),
                'support_threshold':THRESHOLD,'maximum_distance':RADIUS,'split':'validation','test_accessed':False}
    frozen = output/'protocol.json'
    if frozen.exists() and read(frozen)!=protocol:
        raise ValueError('必须使用新的目录保存已改变协议')
    atomic_json(frozen,protocol)
    cv2.setNumThreads(1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    result = {}
    for name in MODELS:
        rows = []
        for number,item in enumerate(registered.rows,1):
            uri = item['uri']
            rec = index[name][uri]
            cache = diagnostic/'probabilities'/name/(rec['sample_id']+'.npy')
            if rec['checkpoint_sha256']!=ids[name] or rec['mask_uri']!=item['mask_uri'] or rec['probability_sha256']!=digest(cache):
                raise ValueError('模型、标签或概率身份变化')
            p = np.load(cache,allow_pickle=False)
            ref = np.load(registered.source(item['mask_uri']),allow_pickle=False)
            if p.shape!=ref.shape or not np.isfinite(p).all():
                raise ValueError('概率网格无效')
            mask = (p>=.5).astype(np.uint8)
            base = mask | cv2.morphologyEx(mask,cv2.MORPH_CLOSE,kernel)
            expanded = seeded_growth(base>0,(cv2.dilate(base,kernel)>0)&(p>=THRESHOLD))
            before,after = (pair_regions(m,ref,'AR') for m in (base>0,expanded))
            if before['candidates']!=after['candidates']:
                raise ValueError('复验改变了候选数量')
            one,two = map(matched_ids,(before,after))
            rows.append({'uri':uri,'date':item['date'],'short_gap':before,'with_extent':after,
                         'gained':sorted(two-one),'lost':sorted(one-two)})
            if number%48==0:
                atomic_json(output/'progress.json',{'state':'evaluating','run':name,'images':number,
                                                       'total':len(registered),'updated_utc':now()})
        rowpath = output/(name+'.json')
        atomic_json(rowpath,rows)
        control,candidate = (totals([r[k] for r in rows]) for k in ('short_gap','with_extent'))
        result[name] = {'baseline':control,'candidate':candidate,'passes_development_gate':gate(control,candidate),
                        'gained':sum(len(r['gained']) for r in rows),'lost':sum(len(r['lost']) for r in rows),
                        'rows_sha256':digest(rowpath)}
    data = {'state':'completed','new_training':False,'results':result,
            'both_archived_seeds_pass':all(r['passes_development_gate'] for r in result.values()),
            'test_accessed':False,'protocol_sha256':digest(frozen),'updated_utc':now()}
    atomic_json(output/'summary.json',data)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return data


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','prior','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
