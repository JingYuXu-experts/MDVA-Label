"""Warm-start paired AR boundary-loss trial with the deployed model and fixed budget."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import torch
from torch.nn import functional as F

from . import reviewed_train as engine
from .ar_bfloat16 import PRECISION, use_bfloat16
from .ar_candidate_consensus import regions
from .ar_precision import POLICY
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_scale_study import cohort_rows
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .inference import load_model
from .journal import append, read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = ('warm_control','warm_boundary')
SEED = 17
EPOCHS = 4
LR = 2e-5
ROOT = Path(__file__).resolve().parents[3]


def boundary_loss(logits, target, _kind):
    target = target.float()
    foreground_touch = F.max_pool2d(target,5,1,2)>0
    background_touch = F.max_pool2d(1-target,5,1,2)>0
    # Weight both sides so the network pays for omissions and for uncontrolled growth.
    weight = 1+2*(foreground_touch&background_touch).float()
    loss = F.binary_cross_entropy_with_logits(logits.float(),target,reduction='none')
    return (loss*weight).sum()/weight.sum()


class FixedAdamRate:
    optim = SimpleNamespace(
        Adam=lambda params, **options: torch.optim.Adam(params,**(options|{'lr':LR})),
        lr_scheduler=torch.optim.lr_scheduler,
    )

    def __getattr__(self, key):
        return getattr(torch,key)


def evaluate(folder, validation, package, kernel, prior):
    path = folder/'last.pt'
    history = engine.load_checkpoint(path)
    status = read(folder/'status.json')
    if history['identity']!=read(folder/'identity.json') or history['epoch']!=EPOCHS or status['state']!='completed':
        raise ValueError('只允许冻结末轮配对比较')
    steps = {int(v['step'].item()) for v in history['optimizer']['state'].values()}
    if steps!={EPOCHS*48}:
        raise ValueError(f'两组固定为192次成功优化，实际记录 {steps}')
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        engine.seed_all(SEED)
        torch.cuda.set_per_process_memory_fraction(.75)
        resources = Resources('cuda')
        model,_ = load_model(package,device='cpu')
        model = use_bfloat16(model)
        model.load_state_dict(history['model'])
        model = model.cuda().eval()
        rows = []
        for i,item in enumerate(validation.rows):
            ref = np.load(validation.source(item['mask_uri']),allow_pickle=False)
            x = validation[i]['image'][None].cuda()
            logits = model(x)
            probabilities = F.interpolate(logits.float().sigmoid(),size=ref.shape,mode='bilinear',align_corners=False)[0,0].cpu().numpy()
            if not np.isfinite(probabilities).all():
                raise ValueError('数值保护发现非有限概率')
            score = pair_regions(regions(probabilities,kernel),ref,'AR')
            before = matched_ids(prior[item['uri']])
            after = matched_ids(score)
            rows.append({'uri':item['uri'],'date':item['date'],'score':score,'gained':sorted(after-before),'lost':sorted(before-after)})
            if i%32==0:
                resources.sample()
        resource = resources.sample()
    file = folder/'development-rows.json'
    atomic_json(file,rows)
    record = {'score':totals([r['score'] for r in rows]),'gained':sum(len(r['gained']) for r in rows),
              'lost':sum(len(r['lost']) for r in rows),'checkpoint_sha256':digest(path),'rows_sha256':digest(file),
              'actual_updates':steps.pop(),'resource':resource,'test_accessed':False}
    atomic_json(folder/'development.json',record)
    return record


def run(dataset, package, cohort, prior, output, cache=DEFAULT_CACHE):
    configure_environment()
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise ValueError('需要RTX 5060的BF16支持')
    output = output_path(output,dataset)
    cv2.setNumThreads(1)
    anchor = read(prior/'summary.json')
    if anchor['test_accessed'] or anchor['rows_sha256']!=digest(prior/'rows.json'):
        raise ValueError('只允许使用既有开发对照')
    old = {r['uri']:r['thresholds']['0.4']['score'] for r in read(prior/'rows.json')}
    initial = read(package/'model.json')
    if initial['id']!='AR-A0-s42' or initial['weights_sha256']!=digest(package/'weights.safetensors'):
        raise ValueError('配对热启必须使用已发布的共同起点')
    # Resolve the archived package's numerical adapter before changing engine hooks.
    verified_start,_ = load_model(package,device='cpu')
    del verified_start
    code = {name:digest(Path(__file__).with_name(name)) for name in ('ar_boundary_finetune.py','ar_bfloat16.py',
                'fast_data.py','ar_seeded_extent.py','ar_candidate_consensus.py','ar_scale_study.py')}
    lock_record = {'data':engine.data_identity(dataset),'cohort_sha256':digest(cohort),'code':code,
                   'model_card_sha256':digest(package/'model.json'),'warm_weights_sha256':initial['weights_sha256'],
                   'seed':SEED,'epochs':EPOCHS,'lr':LR,'effective_batch':8,'precision':PRECISION,
                   'arms':list(ARMS),'paired_extent_baseline_sha256':anchor['rows_sha256'],'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=lock_record:
        raise ValueError('实验代码、队列或固定协议已有变化')
    atomic_json(plan,lock_record)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    train = CachedDataset(dataset,'AR','train',512,cache_root=cache)
    train.rows = cohort_rows(train,read(cohort))
    validation = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    if old.keys()!={r['uri'] for r in validation.rows}:
        raise ValueError('开发划分不一致')

    def provide(dirname, category, split, size):
        if category!='AR' or size!=512 or split not in ('train','validation'):
            raise ValueError('不得打开测试、校准或其他数据划分')
        return train if split=='train' else validation

    def initialize(_spec):
        model,_ = load_model(package,device='cpu')
        return use_bfloat16(model),{'warm_weights_sha256':initial['weights_sha256'],'compute_revision':PRECISION}

    book = {}
    source = engine.SegmentationDataset,engine.architecture,engine.loss_value,engine.code_identity,engine.torch
    for arm in ARMS:
        folder = output/arm
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            break
        cfg = {'id':f'AR-{arm}-s17','category':'AR','model':'unet','size':512,'width':32,'loss':'bce',
               'ar_precision_policy':POLICY,'seed':SEED,'micro_batch':2,'effective_batch':8,
               'min_epochs':EPOCHS,'max_epochs':EPOCHS,'experiment_sha256':digest(plan),'objective':arm}
        progress = {'arm':arm,'target_epoch':EPOCHS,'updated_utc':now()}
        atomic_json(output/'progress.json',{'state':'training',**progress})
        result = read(folder/'development.json')
        if result:
            if result['checkpoint_sha256']!=digest(folder/'last.pt') or result['rows_sha256']!=digest(folder/'development-rows.json'):
                raise ValueError('已完成的配对证据与原始版本不同')
            book[arm] = result
            continue
        status = read(folder/'status.json',{})
        if status.get('state')!='completed':
            try:
                engine.SegmentationDataset = provide
                engine.architecture = initialize
                engine.code_identity = lambda: {**source[3](),**code}
                engine.loss_value = boundary_loss if arm=='warm_boundary' else source[2]
                engine.torch = FixedAdamRate()
                status = engine.train(cfg,dataset,folder,resume=(folder/'last.pt').exists())
            finally:
                engine.SegmentationDataset,engine.architecture,engine.loss_value,engine.code_identity,engine.torch = source
        if status['state']!='completed':
            atomic_json(output/'progress.json',{'state':status['state'],**progress})
            return status
        book[arm] = evaluate(folder,validation,package,kernel,old)
        append(ROOT/'out/training-20261112-v2','development','AR 热启边界对照完成一组',
               f'{arm}固定完成四轮，在既有开发集匹配 {book[arm]["score"]["matched"]} 处。',
               run_id=cfg['id'],details={'report':str(folder/'development.json')})
    finished = len(book)==len(ARMS)
    baseline = anchor['results']['0.4']
    result = {'state':'completed' if finished else 'paused','results':book,'development_target':baseline,
              'passes_gate':finished and gate(baseline,book['warm_boundary']['score']) and
                  gate(book['warm_control']['score'],book['warm_boundary']['score']),
              'protocol_sha256':digest(plan),'updated_utc':now(),'test_accessed':False,'released':False}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':result['state'],'updated_utc':now()})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','cohort','prior','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = parser.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
