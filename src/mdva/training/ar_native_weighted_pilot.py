"""Compare ordinary and size-weighted native AR tiles on the same frozen development images."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch
from torch.nn import functional as F

from .ar_bipolar_proposals import image_data
from .ar_native_tiles import SIDE, add_isolated, fixed_grid, tiled_probabilities
from .ar_scale_study import ROOT, cohort_rows, package_info
from .datasets import SegmentationDataset
from .durable import atomic_checkpoint, atomic_json, commit
from .journal import append, read
from .models import UNet
from .recognition_approximate_audit import pair_regions, totals
from .reviewed_train import load_checkpoint, restore_rng, rng_state, seed_all
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


RUN = 'AR-A0-s42'
ARMS = ('ordinary', 'small_weighted')
EPOCHS = 8
BATCH = 8
THRESHOLD = .5
SEED = 17


def training_tiles(gray, reference):
    """Use the native inference grid; occurrence of an instance determines tile inclusion."""
    sizes = np.unique(reference[reference>0],return_counts=True)
    counts = dict(zip(*sizes,strict=True))
    for grid in fixed_grid():
        tile = reference[grid]
        if not tile.any():
            continue
        # Keep the original instance area across tile boundaries.
        weights = np.ones(tile.shape,dtype=np.uint8)
        for number in np.unique(tile[tile>0]):
            area = counts[number]
            weights[tile==number] = 4 if area<256 else 2 if area<1024 else 1
        yield gray[grid],tile>0,weights


def loss_value(logits, target, weights):
    logits = logits.float()
    loss = F.binary_cross_entropy_with_logits(logits,target,reduction='none')
    bce = (loss*weights).sum()/weights.sum()
    probability = logits.sigmoid().flatten(1)
    truth, scale = target.flatten(1), weights.flatten(1)
    overlap = (probability*truth*scale).sum(1)
    union = (probability*scale).sum(1)+(truth*scale).sum(1)
    present = truth.sum(1)>0
    dice = ((1-(2*overlap+1)/(union+1))*present).sum()/present.sum().clamp_min(1)
    return bce+.5*dice


def decision(baseline, candidate):
    old_misses, old_extra = baseline['unmatched_references'],baseline['unmatched']
    misses, extra = candidate['unmatched_references'],candidate['unmatched']
    return bool((misses<old_misses and misses<=.9*old_misses and extra<=old_extra)
                or (extra<old_extra and extra<=.9*old_extra and misses<=old_misses))


def diagnose_regions(predicted, reference, metrics):
    components, _ = label(predicted)
    found = {r['reference'] for r in metrics['matching_regions']}
    matching = {r['candidate'] for r in metrics['matching_regions']}
    labels, areas = np.unique(reference[reference>0],return_counts=True)
    errors = []
    for identity, area in zip(labels,areas,strict=True):
        if identity in found:
            continue
        partners, overlap = np.unique(components[reference==identity],return_counts=True)
        active = partners>0
        if not active.any():
            reason = 'no_overlap'
        elif (int(overlap[active].sum())>=.75*area and overlap[active].max()<.75*area):
            reason = 'fragmented_overlap'
        elif overlap[active].max()>=.75*area:
            reason = 'candidate_mixed_or_already_matched'
        else:
            reason = 'insufficient_coverage'
        errors.append({'reference':int(identity),'pixels':int(area),'reason':reason,
                       'covered_fraction':float(overlap[active].sum()/area)})
    for i, bounds in enumerate(find_objects(components),1):
        if i not in matching:
            mask = components[bounds]==i
            y,x = bounds
            overlaps = np.unique(reference[bounds][mask])
            errors.append({'candidate':i,'pixels':int(mask.sum()),'reason':'unmatched_candidate',
                           'bbox_xyxy':[x.start,y.start,x.stop,y.stop],
                           'overlapped_reference_ids':overlaps[overlaps>0].tolist()})
    return errors


def prepare(dataset, cohort, quiet, output):
    train = SegmentationDataset(dataset,'AR','train')
    rows = cohort_rows(train,read(cohort))
    marker = read(quiet/'cohort.json')
    if (read(quiet/'summary.json')['cohort_sha256']!=digest(quiet/'cohort.json')
            or marker['screening_sha256']!=digest(quiet/'screening.json')):
        raise ValueError('宁静期对照资料身份改变')
    quiet_rows = [r for r in read(quiet/'screening.json') if r['id'] in marker['cases']]
    # Earlier quiet windows for fit. All later quiet windows are held out, including the ambiguous example.
    background = [r for r in quiet_rows if r['id'].startswith('2018')]
    held = [r for r in quiet_rows if r not in background]
    parts = []
    inventory = []
    for row in rows:
        gray, native = image_data(train,row)
        tiles = list(training_tiles(gray,native))
        parts.extend(tiles)
        inventory.append({'uri':row['uri'],'mask_uri':row['mask_uri'],'tiles':len(tiles),
                          'image_sha256':train.fingerprints[row['uri']]['sha256'],
                          'reference_sha256':train.fingerprints[row['mask_uri']]['sha256']})
    usable_background = 0
    for row in background:
        path = quiet/'hmi'/row['id']/'aligned-los.npy'
        if digest(path)!=row['physical']['array_sha256']:
            raise ValueError('背景物理磁图校验失败')
        physical = np.load(path,allow_pickle=False)
        image = train.source(row['uri'])
        if digest(image)!=row['sha256']:
            raise ValueError('背景原图校验失败')
        with Image.open(image) as im:
            gray = np.asarray(im.convert('L'))
        for grid in fixed_grid():
            field = physical[grid]
            if np.isfinite(field).all() and np.quantile(np.abs(field),.995)<=80:
                parts.append((gray[grid],np.zeros((SIDE,SIDE),dtype=bool),np.ones((SIDE,SIDE),dtype=np.uint8)))
                usable_background += 1
    if not usable_background:
        raise ValueError('缺少独立宁静期且磁场弱的背景图块')
    output.mkdir(parents=True,exist_ok=True)
    hashes = {}
    for i,key in enumerate(('tiles','targets','weights')):
        array = np.stack([item[i] for item in parts])
        path = output/f'{key}.npy'
        commit(path,lambda stream:np.save(stream,array,allow_pickle=False))
        hashes[key] = digest(path)
    receipt = {'training_images':inventory,'fit_quiet_dates':[r['id'] for r in background],
               'held_quiet_dates':[r['id'] for r in held],'patches':len(parts),
               'background_tiles':usable_background,
               'background_screen':'2018 quality-checked and quiet by both SRS reports; |B_LOS| p99.5 <= 80 G',
               'array_hashes':hashes}
    atomic_json(output/'training-input.json',receipt)
    return receipt


def train(output, plan, arm):
    folder = output/arm
    identity = {'protocol_sha256':digest(output/'protocol.json'),'arm':arm}
    sources = read(output/'training-input.json')
    arrays = []
    for name, expected in sources['array_hashes'].items():
        path = output/f'{name}.npy'
        if digest(path)!=expected:
            raise ValueError('训练图块缓存身份不符')
        arrays.append(np.load(path,allow_pickle=False,mmap_mode='r'))
    images, targets, sizes = arrays
    seed_all(plan['seed'])
    model = UNet(width=8).cuda()
    optimizer = torch.optim.AdamW(model.parameters(),lr=.001)
    scaler = torch.amp.GradScaler('cuda')
    checkpoint = folder/'last.pt'
    rng, history = None, []
    if checkpoint.exists():
        saved = load_checkpoint(checkpoint)
        if saved['identity']!=identity:
            raise ValueError('检查点身份与本次训练不符')
        model.load_state_dict(saved['model'])
        optimizer.load_state_dict(saved['optimizer'])
        scaler.load_state_dict(saved['scaler'])
        rng, history = saved['rng'],saved['history']
    if rng is not None:
        restore_rng(rng)
    monitor = Resources()
    completed = len(history)

    def state(status, **details):
        atomic_json(folder/'status.json',{'state':status,'pid':os.getpid(),'completed_epoch':completed,
            'budget':EPOCHS,'updated_utc':now(),**details})

    try:
        for epoch in range(completed+1,EPOCHS+1):
            if (output/'PAUSE').exists():
                state('paused')
                return False
            order = np.random.default_rng(plan['seed']+epoch).permutation(len(images))
            total = 0.
            for offset in range(0,len(order),BATCH):
                indices = order[offset:offset+BATCH]
                x = torch.from_numpy(images[indices,None]).cuda().float()/255.
                y = torch.from_numpy(targets[indices,None]).cuda().float()
                w = torch.from_numpy(sizes[indices,None]).cuda().float() if arm=='small_weighted' else torch.ones_like(y)
                optimizer.zero_grad(set_to_none=True)
                with torch.autocast('cuda',dtype=torch.float16):
                    loss = loss_value(model(x),y,w)
                if not torch.isfinite(loss):
                    raise ValueError('局部训练损失非有限')
                scaler.scale(loss).backward()
                scaler.step(optimizer)
                scaler.update()
                total += float(loss.detach())*len(indices)
                if offset%(BATCH*32)==0:
                    state('running',active_epoch=epoch,patches=offset+len(indices),total_patches=len(order),
                          resource=monitor.sample())
            record = {'epoch':epoch,'loss':total/len(images),'resource':monitor.sample()}
            history.append(record)
            atomic_checkpoint(checkpoint,{'identity':identity,'epoch':epoch,'history':history,
                'model':model.state_dict(),'optimizer':optimizer.state_dict(),'scaler':scaler.state_dict(),
                'rng':rng_state()})
            completed = epoch
            atomic_json(folder/'metrics.json',history)
            state('running',resource=record['resource'])
            print(arm, json.dumps(record),flush=True)
    except Exception as exc:
        state('failed',error=str(exc))
        raise
    state('completed',checkpoint_sha256=digest(checkpoint),resource=monitor.sample())
    return True


def evaluate(dataset, diagnostic, quiet, output):
    identities = read(diagnostic/'identity.json')
    report = read(diagnostic/'report.json')
    if report['state']!='completed' or report['test_unlocked'] or identities['test_accessed']:
        raise ValueError('需要只含验证集的诊断缓存')
    checkpoint = next(r['checkpoint_sha256'] for r in identities['checkpoints'] if r['id']==RUN)
    indexed = {r['uri']:r for r in read(diagnostic/'case-index.json')
              if r['run_id']==RUN and r['split']=='validation' and r['diagnostic_subset']=='validation'}
    dev = SegmentationDataset(dataset,'AR','validation')
    if set(indexed)!={r['uri'] for r in dev.rows}:
        raise ValueError('开发集图像范围改变')
    models = {}
    path_hashes = {}
    for arm in ARMS:
        path = output/arm/'last.pt'
        status = read(output/arm/'status.json')
        saved = load_checkpoint(path)
        if (status['checkpoint_sha256']!=digest(path) or saved['epoch']!=EPOCHS
                or saved['identity']!={'protocol_sha256':digest(output/'protocol.json'),'arm':arm}):
            raise ValueError('训练权重身份不符')
        path_hashes[arm] = status['checkpoint_sha256']
        model = UNet(width=8)
        model.load_state_dict(saved['model'])
        models[arm] = model.cuda().eval()

    def masks(gray, global_mask):
        return {'baseline':global_mask,**{
            arm:add_isolated(global_mask,tiled_probabilities(model,gray)>=THRESHOLD)
            for arm,model in models.items()}}

    rows = []
    monitor = Resources()
    with torch.inference_mode():
        for i,row in enumerate(dev.rows,1):
            gray, reference = image_data(dev,row)
            entry = indexed[row['uri']]
            path = diagnostic/'probabilities'/RUN/(entry['sample_id']+'.npy')
            if (entry['mask_uri']!=row['mask_uri'] or entry['checkpoint_sha256']!=checkpoint
                    or digest(path)!=entry['probability_sha256']):
                raise ValueError('开发预测缓存身份不符')
            prob = np.load(path,allow_pickle=False)
            if prob.shape!=reference.shape or not np.isfinite(prob).all():
                raise ValueError('开发概率网格无效')
            current = masks(gray,prob>=.5)
            ratings = {name:pair_regions(mask,reference,'AR') for name,mask in current.items()}
            errors = {name:diagnose_regions(mask,reference,ratings[name]) for name,mask in current.items()}
            rows.append({'uri':row['uri'],'time_utc':row['time_utc'],'scores':ratings,'errors':errors})
            if i%16==0:
                atomic_json(output/'progress.json',{'state':'evaluating','images':i,'total':len(dev),
                                                    'resource':monitor.sample()})
        quiet_ids = set(read(output/'training-input.json')['held_quiet_dates'])
        quiet_rows = []
        for case in read(quiet/'screening.json'):
            if case['id'] not in quiet_ids:
                continue
            raw = quiet/'predictions'/case['id']
            original = read(raw/'candidates.json')
            if original['image_sha256']!=digest(dev.source(case['uri'])):
                raise ValueError('宁静期原图校验失败')
            with Image.open(dev.source(case['uri'])) as image:
                gray = np.array(image.convert('L'))
            path = raw/'candidate-mask.png'
            if digest(path)!=original['assets']['candidate-mask.png']:
                raise ValueError('宁静期预测校验失败')
            with Image.open(path) as mask:
                current = masks(gray,np.asarray(mask)>0)
            quiet_rows.append({'id':case['id'],'components':{name:label(mask)[1] for name,mask in current.items()}})
    atomic_json(output/'images.json',rows)
    atomic_json(output/'quiet-replay.json',quiet_rows)
    metrics = {name:totals([r['scores'][name] for r in rows]) for name in ('baseline',*ARMS)}
    arms = {}
    for arm in ARMS:
        arms[arm] = {'development_gate':decision(metrics['baseline'],metrics[arm]),
            'unmatched_delta':metrics[arm]['unmatched']-metrics['baseline']['unmatched'],
            'missed_delta':metrics[arm]['unmatched_references']-metrics['baseline']['unmatched_references']}
    result = {'state':'completed','updated_utc':now(),'development_images':len(rows),'results':metrics,
        'errors':{name:dict(Counter(e['reason'] for r in rows for e in r['errors'][name]))
                  for name in metrics},
        'quiet_window_images':len(quiet_rows),'quiet_images_with_candidates':{
            name:sum(r['components'][name]>0 for r in quiet_rows) for name in metrics},
        'decisions':arms,'checkpoints':path_hashes,'resource':monitor.sample(),
        'images_sha256':digest(output/'images.json'),'protocol_sha256':digest(output/'protocol.json'),
        'test_accessed':False,'released':False}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','images':len(rows),'total':len(rows)})
    return result


def run(dataset,cohort,package,diagnostic,quiet,output,seed):
    configure_environment()
    output = output_path(output,dataset)
    if (output/'summary.json').exists():
        raise ValueError('本次运行已完成')
    card,_,_ = package_info(package)
    inputs = {'dataset':digest(dataset/'manifest-hashes.json'),'training_cohort':digest(cohort),
        'baseline_weights':card['weights_sha256'],'baseline_cache':digest(diagnostic/'case-index.json'),
        'quiet_screening':digest(quiet/'screening.json'),
        'code':{name:digest(Path(__file__).with_name(name)) for name in
                ('ar_native_weighted_pilot.py','ar_native_tiles.py','models.py','reviewed_train.py',
                 'recognition_approximate_audit.py','runtime.py','durable.py')}}
    frozen = read(output/'training-input.json')
    plan = {'seed':seed,'epochs':EPOCHS,'batch':BATCH,'tile_side':SIDE,'probability_threshold':THRESHOLD,
            'arms':list(ARMS),'inputs':inputs,'test_accessed':False,
            'reference_coverage':.75,'candidate_coverage':.5,'minimum_relative_reduction':.10}
    old = read(output/'protocol.json')
    if old is not None and old!={**plan,'training_input_sha256':digest(output/'training-input.json')}:
        raise ValueError('冻结协议身份变化，请用新的运行目录')
    if frozen is None:
        prepare(dataset,cohort,quiet,output)
    plan['training_input_sha256'] = digest(output/'training-input.json')
    atomic_json(output/'protocol.json',plan)
    log = ROOT/'out/training-20261112-v2'
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(min(.75,6*2**30/torch.cuda.get_device_properties(0).total_memory))
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        append(log,'development','AR 原分辨率图块对照启动','同图块普通训练和小区域加权训练。旧正式队列保持暂停。',
               details={'research_directory':str(output),'seed':seed,'epochs':EPOCHS})
        for arm in ARMS:
            if not train(output,plan,arm):
                return {'state':'paused'}
        return evaluate(dataset,diagnostic,quiet,output)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','cohort','package','diagnostic','quiet','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--seed',type=int,choices=(17,42,2026),default=SEED)
    print(json.dumps(run(**vars(parser.parse_args())),ensure_ascii=False))
