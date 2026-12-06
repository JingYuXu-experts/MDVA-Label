"""Train nested AR cohorts with identical initialization and optimizer-update counts."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from functools import partial
from itertools import combinations
import os
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import DataLoader

from . import reviewed_train as engine
from .ar_bfloat16 import PRECISION, architecture
from .ar_precision import POLICY
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .journal import append, read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = ('25','50','100')
DRAW_COUNT = 3096
EPOCHS = 8
BATCH = 8
ROOT = Path(__file__).resolve().parents[3]


class FixedDrawDataset:
    def __init__(self, data, selected):
        self.data = data
        self.indices = [i for i,row in enumerate(data.rows) if row['uri'] in selected]
        if len(self.indices)!=len(selected) or len(self.indices)>DRAW_COUNT:
            raise ValueError('所选样本须在训练缓存内并能在一轮内全部遍历')

    def __len__(self):
        return DRAW_COUNT

    def __getitem__(self, index):
        return self.data[self.indices[index]]


def draw_order(size, seed, epoch):
    if not 0 < size <= DRAW_COUNT:
        raise ValueError('训练子集大小超出固定抽样预算')
    rng = np.random.default_rng(seed+epoch*100003)
    order = []
    while len(order) < DRAW_COUNT:
        order.extend(rng.permutation(size).tolist())
    return order[:DRAW_COUNT]


def cohort_uris(cohort, arm):
    return {uri for group in cohort['arms'][arm] for uri in cohort['groups'][group]['uris']}


def inputs(study, dataset):
    cohort = read(study/'cohorts.json')
    if (cohort['split']!='train' or cohort['test_accessed'] or cohort['seed']!=17
            or cohort['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('冻结训练子集身份不一致')
    return cohort


def train_protocol(study, dataset, cache, compute_revision):
    return {'cohorts_sha256':digest(study/'cohorts.json'),'data':engine.data_identity(dataset),
        'cache':{split:digest(cache/f'AR-{split}-512'/'manifest.json') for split in ('train','validation')},
        'seed':17,'epochs':EPOCHS,'batch':BATCH,'draws_per_epoch':DRAW_COUNT,
        'updates_per_epoch':DRAW_COUNT//BATCH,'arm_order':list(ARMS),'sampling':'deterministic repeated permutations',
        'comparison_checkpoint':'last at identical budget','score_threshold':.5,
        'compute_revision':compute_revision,
        'untrained_initialization':True,'test_accessed':False,
        'code':{name:digest(Path(__file__).with_name(name)) for name in (
            'ar_grouped_data_study.py','fast_data.py','ar_precision.py','ar_bfloat16.py','recognition_approximate_audit.py')}}


@contextmanager
def controlled_engine(training, validation, protocol):
    old = engine.SegmentationDataset,engine.loader_for,engine.architecture,engine.code_identity

    def loader(data, config, epoch, micro_batch):
        return DataLoader(data,batch_size=micro_batch,num_workers=0,pin_memory=True,
                          sampler=draw_order(len(data.indices),config['seed'],epoch))

    def dataset_factory(directory, category, split, size):
        if category!='AR' or size!=512 or split not in ('train','validation'):
            raise ValueError('研究仅支持AR的训练和开发划分')
        return training if split=='train' else validation

    try:
        engine.SegmentationDataset = dataset_factory
        engine.loader_for = loader
        engine.architecture = architecture
        engine.code_identity = lambda: {**old[3](),**protocol['code']}
        yield
    finally:
        engine.SegmentationDataset,engine.loader_for,engine.architecture,engine.code_identity = old


def category_rows(validation, arm_path):
    with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
        model_identity = read(arm_path/'identity.json')
        checkpoint = engine.load_checkpoint(arm_path/'last.pt')
        if checkpoint['identity']!=model_identity or checkpoint['epoch']!=EPOCHS:
            raise ValueError('只允许固定预算终点权重')
        torch.cuda.set_per_process_memory_fraction(.75)
        monitor = Resources('cuda')
        model,_ = architecture(model_identity['config'])
        model.load_state_dict(checkpoint['model'])
        model = model.cuda().eval()
        details, strata = [], {}
        for i,row in enumerate(validation.rows):
            image = validation[i]['image'][None].cuda()
            with torch.autocast('cuda',dtype=torch.float16):
                logits = model(image)
            ref = np.load(validation.source(row['mask_uri']),allow_pickle=False)
            probability = torch.nn.functional.interpolate(logits.float().sigmoid(),size=ref.shape,
                mode='bilinear',align_corners=False)[0,0].cpu().numpy()
            score = pair_regions(probability>=.5,ref,'AR')
            found = {m['reference'] for m in score['matching_regions']}
            counts = np.bincount(ref.ravel())
            boxes = {}
            # Disk center/radius follow the frozen standardized-grid convention;
            # the radial band is a diagnostic proxy, never a physical coordinate.
            for identity,pixels in enumerate(counts[1:],1):
                if not pixels:
                    continue
                y,x = np.nonzero(ref==identity)
                boxes[identity] = (x.min(),y.min(),x.max(),y.max())
                radial = np.hypot(y.mean()-(ref.shape[0]-1)/2,x.mean()-(ref.shape[1]-1)/2)
                flags = ['under256'] if pixels<256 else []
                if radial >= .75*min(ref.shape)/2:
                    flags.append('outer_grid_band')
                for flag in flags:
                    strata.setdefault(flag,Counter()).update(references=1,matched=int(identity in found))
            nearby = set()
            for (a,first),(b,second) in combinations(boxes.items(),2):
                dx = max(first[0]-second[2],second[0]-first[2],0)
                dy = max(first[1]-second[3],second[1]-first[3],0)
                if np.hypot(dx,dy)<=32:
                    nearby.update((a,b))
            if nearby:
                strata.setdefault('nearby_regions_bbox_32px',Counter()).update(
                    images=1,references=len(nearby),matched=len(nearby & found))
            details.append({'uri':row['uri'],'date':row['date'],'score':score})
            if i%32==0:
                monitor.sample()
        steps = {int(state['step'].item()) for state in checkpoint['optimizer']['state'].values()}
        if len(steps)!=1:
            raise ValueError('所有参与更新的U-Net参数须有统一的优化步数')
        return details,strata,monitor.sample(),steps.pop()


def run(dataset, study, cache, compute_revision):
    configure_environment()
    study = output_path(study,dataset)
    cohort = inputs(study,dataset)
    if compute_revision==PRECISION and (not torch.cuda.is_available() or not torch.cuda.is_bf16_supported()):
        raise ValueError('CUDA设备没有BF16支持')
    protocol = train_protocol(study,dataset,cache,compute_revision)
    path = study/'training-protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('数据量实验协议已冻结，请建立新版本')
    atomic_json(path,protocol)
    results = {}
    raw_train = None
    for arm in ARMS:
        folder = study/f'cohort-{arm}'
        if (study/'PAUSE').exists() or (folder/'PAUSE').exists():
            break
        result_path = folder/'development.json'
        if result_path.exists():
            previous = read(result_path)
            if (previous['protocol_sha256']!=digest(path) or previous['checkpoint_sha256']!=digest(folder/'last.pt')
                    or previous['rows_sha256']!=digest(folder/'development-rows.json')):
                raise ValueError('完成结果身份改变')
            results[arm] = previous
            continue
        if raw_train is None:
            source = partial(CachedDataset,cache_root=cache)
            raw_train = source(dataset,'AR','train',512)
            validation = source(dataset,'AR','validation',512)
        training = FixedDrawDataset(raw_train,cohort_uris(cohort,arm))
        config = {'id':f'AR-grouped-{arm}-s17','category':'AR','model':'unet','size':512,'width':32,
            'ar_precision_policy':POLICY,'seed':17,'loss':'bce','micro_batch':2,'effective_batch':BATCH,
            'max_epochs':EPOCHS,'min_epochs':EPOCHS,'study_sha256':digest(path),'cohort_percent':int(arm),
            'compute_revision':compute_revision}
        status = read(folder/'status.json',{})
        if status.get('state')!='completed' or status.get('completed_epoch')!=EPOCHS:
            atomic_json(study/'progress.json',{'state':'training','arm':arm,'pid':os.getpid(),
                'images':len(training.indices),'draws_per_epoch':DRAW_COUNT,'epochs':EPOCHS,'updated_utc':now()})
            with controlled_engine(training,validation,protocol):
                status = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
        if status['state']!='completed' or status['completed_epoch']!=EPOCHS:
            atomic_json(study/'progress.json',{'state':status['state'],'arm':arm,'updated_utc':now()})
            return
        details,strata,resource,actual_updates = category_rows(validation,folder)
        atomic_json(folder/'development-rows.json',details)
        result = {'score':totals([row['score'] for row in details]),'strata':strata,'resource':resource,
            'successful_optimizer_updates':actual_updates,'attempted_optimizer_updates':EPOCHS*DRAW_COUNT//BATCH,
            'checkpoint_sha256':digest(folder/'last.pt'),'rows_sha256':digest(folder/'development-rows.json'),
            'protocol_sha256':digest(path),'test_accessed':False}
        atomic_json(result_path,result)
        results[arm] = result
        append(ROOT/'out/training-20261112-v2','development','AR 样本量对照完成一组',
               f'{arm}% 样本组完成 {EPOCHS} 轮，在完整开发集匹配 {result["score"]["matched"]} 处。',
               run_id=config['id'],details={'report':str(result_path),'score':result['score']})
    state = 'completed' if len(results)==len(ARMS) else 'paused'
    atomic_json(study/'summary.json',{'state':state,'results':results,'updated_utc':now(),'test_accessed':False})
    atomic_json(study/'progress.json',{'state':state,'finished_arms':list(results),'updated_utc':now()})


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',required=True,type=Path)
    parser.add_argument('--study',required=True,type=Path)
    parser.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    parser.add_argument('--compute-revision',choices=('original_fp16',PRECISION),default=PRECISION)
    args = parser.parse_args()
    study = output_path(args.study,args.dataset)
    with exclusive(study/'study.lock'):
        try:
            run(args.dataset,study,args.cache,args.compute_revision)
        except Exception as exc:
            atomic_json(study/'progress.json',{'state':'failed','error':str(exc),'updated_utc':now()})
            raise
