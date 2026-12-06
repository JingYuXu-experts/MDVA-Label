"""Archive individual AR region geometry from three fixed enhanced checkpoints."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects,label
import torch

from .ar_candidate_consensus import MODELS,regions
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT,predict
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json,commit
from .journal import read
from .recognition_approximate_audit import pair_regions
from .run_locations import run_folder
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


def describe(probability,mask):
    raster,_ = label(mask)
    result = []
    for i,box in enumerate(find_objects(raster),1):
        values = probability[box][raster[box]==i]
        result.append({'component':i,'area':int(values.size),'mean':float(values.mean()),
                       'p90':float(np.quantile(values,.90)),'strong_fraction':float(np.mean(values>=.70))})
    return result


def run(dataset,experiment,replay,guard,opportunity,output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    setting = read(opportunity/'summary.json')
    guard_report = read(guard/'summary.json')
    if (setting['test_accessed'] or guard_report['test_accessed']
            or setting['rows_sha256']!=digest(opportunity/'missed-by-s42.json')
            or guard_report['protocol_sha256']!=digest(guard/'protocol.json')):
        raise ValueError('使用已核验的旧开发证据及训练来源')
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':digest(dataset/'manifest-hashes.json'),
                'guard_protocol_sha256':digest(guard/'protocol.json'),'opportunity_sha256':digest(opportunity/'summary.json'),
                'models':{},'reporting_splits':['fit','hold','development'],'test_accessed':False,'deployed':False}
    baselines,plans = {},{}
    for model in MODELS:
        seed = model.rsplit('-',1)[-1]
        folder = replay/seed
        summary,config = (read(folder/name) for name in ('summary.json','protocol.json'))
        value = digest(run_folder(experiment,model)/'best.pt')
        if (summary['test_accessed'] or summary['state']!='completed' or config['checkpoint_sha256']!=value
                or config['manifest_sha256']!=protocol['manifest_sha256']
                or summary['protocol_sha256']!=digest(folder/'protocol.json')
                or summary['rows_sha256']!=digest(folder/'rows.json')
                or setting['sources_sha256'][seed]!=digest(folder/'summary.json')):
            raise ValueError('各权重必须来自已完成的同协议旧开发对照')
        protocol['models'][model] = value
        baselines[model] = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(folder/'rows.json')}
        plans[model] = config['display_luts'][config['arms'].index('contrast_stronger')]
    if any(lut!=plans[MODELS[0]] for lut in plans.values()):
        raise ValueError('三个权重的增强方式不同')
    training = SegmentationDataset(dataset,'AR','train')
    dev = SegmentationDataset(dataset,'AR','validation')
    lookup = {r['uri']:r for r in training.rows}
    cohorts = read(guard/'protocol.json')['training_splits']
    if (set(cohorts)!={'fit','hold'} or len(cohorts['fit'])!=288 or len(cohorts['hold'])!=96
            or len(set(cohorts['fit']+cohorts['hold']))!=384 or not set(cohorts['fit']+cohorts['hold'])<=lookup.keys()):
        raise ValueError('局部匹配拟合只允许先前冻结训练组')
    splits = {name:(training,[lookup[uri] for uri in uris]) for name,uris in cohorts.items()}
    splits['development'] = dev,dev.rows
    if len(dev)!=276 or any(scores.keys()!={r['uri'] for r in dev.rows} for scores in baselines.values()):
        raise ValueError('开发图像集合与基线不同')
    lock = output/'protocol.json'
    if lock.exists() and read(lock)!=protocol:
        raise ValueError('候选归档协议发生变化')
    atomic_json(lock,protocol)
    identity = digest(lock)
    lut = plans[MODELS[0]]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    results = {}
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        models,sizes = {},{}
        for model_id in MODELS:
            models[model_id],info,saved = load_model(experiment,model_id,dataset)
            del saved
            sizes[model_id] = info['config']['size']
        resource = Resources('cuda')
        for name,(data,examples) in splits.items():
            rows = []
            for i,item in enumerate(examples,1):
                if (output/'PAUSE').exists():
                    atomic_json(output/'progress.json',{'state':'paused','stage':name,'evaluated':i-1,'updated_utc':now()})
                    return
                uri = item['uri']
                file = output/name/f'{i:04}.npz'
                note = file.with_suffix('.json')
                row = read(note)
                if row:
                    if row['uri']!=uri or row['protocol_sha256']!=identity or row['geometry_sha256']!=digest(file):
                        raise ValueError('归档候选的图像或文件身份变化')
                else:
                    with Image.open(data.source(uri)) as im:
                        gray = im.convert('L').point(lut)
                    masks,attributes = {},{}
                    for model_id,model in models.items():
                        p = predict(model,gray,sizes[model_id],'cuda')
                        binary = regions(p,kernel)
                        attributes[model_id] = describe(p,binary)
                        masks[model_id] = binary
                    ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
                    scores = {model_id:pair_regions(mask,ref,'AR') for model_id,mask in masks.items()}
                    if name=='development' and any(score!=baselines[model_id][uri] for model_id,score in scores.items()):
                        raise ValueError('开发图某个权重的候选没有逐像素复现')
                    packed = np.packbits(np.stack([masks[model_id] for model_id in MODELS]),axis=2)
                    commit(file,lambda stream:np.savez_compressed(stream,masks=packed))
                    row = {'uri':uri,'date':item['date'],'file':file.name,'protocol_sha256':identity,
                           'geometry_sha256':digest(file),'scores':scores,'components':attributes}
                    atomic_json(note,row)
                rows.append(row)
                if i%16==0 or i==len(examples):
                    resource.sample()
                    atomic_json(output/'progress.json',{'state':'running','stage':name,'evaluated':i,
                                'total':len(examples),'updated_utc':now()})
            results[name] = {'images':len(rows),'components':sum(len(v) for r in rows for v in r['components'].values())}
            atomic_json(output/(name+'.json'),rows)
        usage = resource.sample()
    files = {name:digest(output/(name+'.json')) for name in splits}
    report = {'state':'completed','partitions':results,'rows_sha256':files,'protocol_sha256':identity,
              'resource':usage,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','replay','guard','opportunity','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
