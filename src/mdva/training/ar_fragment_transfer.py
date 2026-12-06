"""Check frozen AR fragment joins on another isolated training cohort."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_grouped_cohorts import observation_groups
from .ar_instance_guard import components, protect
from .ar_local_fragment_replay import bridges, combine
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_small_extent_guard import checked_model
from .ar_three_view_select import as_mask
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_frozen
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import configure_environment, digest, exclusive, now, output_path


PRIMARY = 'prediction:24'
SECONDARY = 'distance:8'


def disjoint_fallback(primary, secondary):
    accepted = []
    used = set()
    occupied = set()
    for entry in (*primary,*secondary):
        ids = set(entry['identities'])
        points = {tuple(x) for x in entry['path']}
        if ids&used or points&occupied:
            continue
        accepted.append(entry)
        used.update(ids)
        occupied.update((y+dy,x+dx) for y,x in points for dy,dx in ((0,0),(0,1),(0,-1),(1,0),(-1,0)))
    if accepted[:len(primary)] != list(primary):
        raise ValueError('主规则含重复端点或相互接触的路径')
    return accepted


def assess(base, reference, before, actions):
    mask = base.copy()
    for entry in actions:
        yy,xx = np.asarray(entry['path']).T
        mask[yy,xx] = True
    score = pair_regions(mask,reference,'AR') if actions else before
    if score['candidates']!=before['candidates']-len(actions):
        raise ValueError('补充连接互相触碰，造成额外合并')
    old,new = matched_ids(before),matched_ids(score)
    return {'score':score,'gained':sorted(new-old),'lost':sorted(old-new),'actions':len(actions)}


def summarize(rows):
    arms = {}
    for name in ('prediction','with_short_fallback'):
        used = [row['arms'][name] for row in rows]
        arms[name] = {'score':totals([r['score'] for r in used]),
                      'gained':sum(len(r['gained']) for r in used),'lost':sum(len(r['lost']) for r in used),
                      'actions':sum(r['actions'] for r in used)}
    return {'baseline':totals([r['baseline'] for r in rows]),'arms':arms,'images':len(rows)}


@torch.inference_mode()
def run(dataset,experiment,training,archive,package,trial,transfer,output):
    configure_environment()
    cv2.setNumThreads(1)
    studies = read(trial/'summary.json'),read(training/'summary.json'),read(transfer)
    local,history,holdout = studies
    merge_plan,origin,trained = (read(p/'protocol.json') for p in (trial,archive/'s42',training))
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (*studies,merge_plan,origin,trained))
            or any(r['manifest_sha256']!=manifest for r in (merge_plan,origin,trained,holdout))
            or any(r['state']!='completed' for r in (local,history))
            or local['protocol_sha256']!=digest(trial/'protocol.json')
            or local['development_sha256']!=digest(trial/'development.json')
            or holdout['training_protocol_sha256']!=digest(training/'protocol.json')
            or merge_plan['training_sha256']!=digest(training/'summary.json')
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=origin['checkpoint_sha256']
            or tuple(local['policies']['prediction']['rule'])!=('prediction',24)
            or tuple(local['policies']['distance']['rule'])!=('distance',8)):
        raise ValueError('迁移核对必须沿用相同的留出、训练身份与既定规则')
    train,dev = (SegmentationDataset(dataset,'AR',name) for name in ('train','validation'))
    by_uri = {row['uri']:row for row in train.rows}
    held = set(holdout['fit_uris'])
    excluded = set(trained['hold_uris'])|set(trained['training_uris'])
    if (len(held)!=72 or any(held&members and excluded&members for members in (
            {r['uri'] for r in g} for g in observation_groups(train.rows)))):
        raise ValueError('迁移组与训练或早期留出共享日期或活动区')
    plan = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'trial_sha256':digest(trial/'summary.json'),
            'transfer_sha256':digest(transfer),'primary':PRIMARY,'fallback':SECONDARY,
            'policy':'Only add the preselected shortest-gap actions that share neither anchor nor path contact.',
            'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('迁移实验规则已冻结')
    atomic_json(path,plan)
    torch.cuda.set_per_process_memory_fraction(.73)
    identity = digest(path)
    primary,cfg,state = load_frozen(experiment,MODELS[0],dataset)
    del state
    stage = history['results']['instance_coverage']['development']
    secondary,card = checked_model(package,training/'instance_coverage/last.pt',stage['checkpoint_sha256'],trained['epochs'])
    if card['weights_sha256']!=trained['weights_sha256']:
        raise ValueError('训练包身份改变')
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    def evaluate_train_image(uri):
        row = by_uri[uri]
        ref = np.load(train.source(row['mask_uri']),allow_pickle=False)
        with Image.open(train.source(uri)) as image:
            feed = image.convert('L').point(lut)
        p = predict(primary,feed,cfg['config']['size'],'cuda')
        q = predict(secondary,feed,card['config']['size'],'cuda')
        joined,_ = protect(components(regions(p,kernel)),components(regions(q,kernel)),p,extra=True)
        before = as_mask(joined)
        baseline = pair_regions(before,ref,'AR')
        mapped,edges = bridges(before,p,q,None)
        _,p_actions = combine(mapped,edges['prediction'],24,'prediction')
        _,d_actions = combine(mapped,edges['distance'],8,'distance')
        options = {'prediction':p_actions,'with_short_fallback':disjoint_fallback(p_actions,d_actions)}
        arms = {name:assess(before,ref,baseline,actions) for name,actions in options.items()}
        return {'uri':uri,'date':row['date'],'baseline':baseline,'arms':arms,'protocol_sha256':identity}

    def evaluate_group(name, uris):
        rows = []
        for index,uri in enumerate(sorted(uris),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停，重新运行将复用已核验记录')
            entry = output/name/f'{index:03}.json'
            result = read(entry)
            if result is None:
                result = evaluate_train_image(uri)
                atomic_json(entry,result)
            if result['uri'] != uri or result['protocol_sha256'] != identity:
                raise ValueError('缓存身份发生变化')
            rows.append(result)
            if index%16==0 or index==len(uris):
                atomic_json(output/'progress.json',{'state':'running','stage':name,'pid':os.getpid(),
                                                    'processed':index,'total':len(uris),'updated_utc':now()})
        atomic_json(output/(name+'.json'),rows)
        return summarize(rows)

    held_seen = evaluate_group('hold',trained['hold_uris'])
    if held_seen['baseline']!=local['hold_baseline'] or held_seen['arms']['prediction']!=local['hold'][PRIMARY]:
        raise ValueError('原始留出对照无法复现')
    verifying = evaluate_group('transfer',held)
    atomic_json(output/'transfer-summary.json',verifying)
    development = []
    dev_lookup = {row['uri']:row for row in dev.rows}
    for row in read(trial/'development.json'):
        base = row['baseline']
        before = row['arms'][PRIMARY]
        actions = disjoint_fallback(before['actions'],row['arms'][SECONDARY]['actions'])
        orig = {**before,'actions':len(before['actions'])}
        alternate = orig
        if len(actions)>len(before['actions']):
            location = trial/row['geometry']
            if digest(location)!=row['geometry_sha256']:
                raise ValueError('已缓存的候选范围变化')
            with np.load(location,allow_pickle=False) as saved:
                raster = np.unpackbits(saved['base'],axis=1).astype(bool)
            reference = np.load(dev.source(dev_lookup[row['uri']]['mask_uri']),allow_pickle=False)
            if pair_regions(raster,reference,'AR')!=base:
                raise ValueError('开发保护方案无法重放')
            alternate = assess(raster,reference,base,actions)
        development.append({'uri':row['uri'],'date':row['date'],'baseline':base,
                            'arms':{'prediction':orig,'with_short_fallback':alternate}})
    developed = summarize(development)
    atomic_json(output/'development.json',development)
    # Report against all observed baselines. The secondary path is diagnostic when it loses a known match.
    accepted = [name for name,r in developed['arms'].items()
                if gate(developed['baseline'],r['score']) and all(not group['arms'][name]['lost']
                    and group['arms'][name]['score']['unmatched']<=group['baseline']['unmatched']
                    for group in (verifying,held_seen))
                and not r['lost']]
    result = {'state':'completed','hold':held_seen,'transfer':verifying,'development':developed,'accepted':accepted,
              'protocol_sha256':identity,'development_sha256':digest(output/'development.json'),
              'historical_screen_candidate_images_unchanged_by_construction':True,
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','training','archive','package','trial','transfer','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'),exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(args)),flush=True)
