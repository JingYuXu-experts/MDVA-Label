"""Compare saved peak and fixed endpoint of the AR full-cohort training run on CPU."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
import torch

from .ar_bfloat16 import architecture
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .reviewed_train import load_checkpoint
from .runtime import digest, now, output_path


def run(dataset, study, output):
    torch.set_num_threads(3)
    output = output_path(output,dataset)
    folder = study/'cohort-100'
    trial = read(study/'summary.json')
    protocol = read(study/'training-protocol.json')
    contribution = read(folder/'development.json')
    if trial['state']!='completed' or trial['test_accessed'] or protocol['test_accessed']:
        raise ValueError('只诊断旧开发集上固定的已完成运行')
    paths = {kind:folder/f'{kind}.pt' for kind in ('best','last')}
    fingerprints = {k:digest(p) for k,p in paths.items()}
    if contribution['checkpoint_sha256']!=fingerprints['last'] or contribution['rows_sha256']!=digest(folder/'development-rows.json'):
        raise ValueError('固定末轮身份不一致')
    models = {}
    epochs = {}
    identity = read(folder/'identity.json')
    for mode,path in paths.items():
        checkpoint = load_checkpoint(path)
        if checkpoint['identity']!=identity:
            raise ValueError('诊断权重与正式实验无关')
        epochs[mode] = checkpoint['epoch']
        model,_ = architecture(identity['config'])
        model.load_state_dict(checkpoint['model'])
        models[mode] = model.eval()
    status = read(folder/'status.json')
    if epochs!={'best':status['best_epoch'],'last':protocol['epochs']}:
        raise ValueError('验证最优与固定末轮的登记身份不一致')
    data = SegmentationDataset(dataset,'AR','validation',512)
    if len(data)!=276:
        raise ValueError('开发图身份范围变化')
    rows = []
    with torch.inference_mode():
        for start in range(0,len(data),4):
            span = range(start,min(start+4,len(data)))
            x = torch.stack([data[i]['image'] for i in span])
            logits = {k:m(x) for k,m in models.items()}
            if any(not p.isfinite().all() for p in logits.values()):
                raise ValueError('归档检查点产生非有限输出')
            fields = {k:torch.nn.functional.interpolate(p.sigmoid(),size=(1024,1024),mode='bilinear',
                                                       align_corners=False)[:,0].numpy() for k,p in logits.items()}
            for offset,index in enumerate(span):
                source = data.rows[index]
                ref = np.load(data.source(source['mask_uri']),allow_pickle=False)
                results = {}
                for k,values in fields.items():
                    probability = values[offset]
                    mask = probability>=.5
                    results[k] = {'regions':pair_regions(mask,ref,'AR'),
                                  'foreground_pixels':int(mask.sum()),'reference_pixels':int((ref>0).sum()),
                                  'hit_pixels':int(np.count_nonzero(mask & (ref>0))),
                                  'score_in_reference_median':float(np.median(probability[ref>0]))}
                rows.append({'uri':source['uri'],'date':source['date'],'results':results})
            if len(rows)%32==0:
                atomic_json(output/'progress.json',{'state':'evaluating','images':len(rows),'total':len(data),'updated_utc':now()})
    atomic_json(output/'rows.json',rows)
    result = {}
    for mode in epochs:
        record = [r['results'][mode] for r in rows]
        counts = Counter()
        for r in record:
            counts.update({k:r[k] for k in ('foreground_pixels','reference_pixels','hit_pixels')})
        result[mode] = {**totals([r['regions'] for r in record]),'epoch':epochs[mode],
                        'foreground_counts':dict(counts),'images_with_no_predictions':sum(r['foreground_pixels']==0 for r in record),
                        'median_score_inside_reference':float(np.median([r['score_in_reference_median'] for r in record]))}
    summary = {'state':'completed','results':result,'checkpoint_sha256':fingerprints,'rows_sha256':digest(output/'rows.json'),
               'training_protocol_sha256':digest(study/'training-protocol.json'),'stored_gpu_endpoint':contribution['score'],
               'scope':'CPU FP32 diagnostic of previously registered development data; the fixed GPU budget result is kept.',
               'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','images':len(rows),'total':len(data),'updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','study','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
