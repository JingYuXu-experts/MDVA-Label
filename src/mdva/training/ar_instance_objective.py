"""Compare pixel-boundary training with per-activity-region coverage supervision."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch
from torch.nn import functional as F

from . import reviewed_train as engine
from .ar_boundary_finetune import boundary_loss
from .ar_precision import POLICY
from .ar_protected_merge import gate, matched_ids
from .ar_weak_view_finetune import EFFECTIVE_BATCH, EPOCHS, LR, ROOT, SEED, evaluate, progress, training_adapter
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .inference import load_model
from .journal import append, read
from .runtime import configure_environment, digest, exclusive, now, output_path


ARMS = ('pixel_boundary','instance_coverage')
COVERAGE_TARGET = .82
BRIDGE_KERNEL = 7


def score_margins(logits, target):
    """Each foreground region contributes once, irrespective of area."""
    labels = target[:,0].long()
    count = int(labels.amax().item())+1
    flat = labels.flatten(1)
    probabilities = (2*logits[:,0].float()).sigmoid().flatten(1)
    shape = (len(labels),count)
    weight = probabilities.new_zeros(shape)
    area = weight.scatter_add(1,flat,torch.ones_like(probabilities))
    positive = weight.scatter_add(1,flat,probabilities)
    coverage = positive[:,1:]/area[:,1:].clamp_min(1)
    active = area[:,1:]>0
    misses = (F.relu(COVERAGE_TARGET-coverage).square()*active).sum()/active.sum().clamp_min(1)
    encoded = labels[:,None].float()
    smallest = torch.where(encoded>0,encoded,float(count))
    biggest = F.max_pool2d(encoded,BRIDGE_KERNEL,1,BRIDGE_KERNEL//2)
    smallest = -F.max_pool2d(-smallest,BRIDGE_KERNEL,1,BRIDGE_KERNEL//2)
    gaps = (encoded==0)&(biggest>smallest)
    joining = ((logits.float().sigmoid()**2)*gaps).sum()/gaps.sum().clamp_min(1)
    return misses,joining


def loss(logits, target, kind):
    base = boundary_loss(logits,target>0,kind)
    if kind!='instance_coverage':
        return base
    misses,joining = score_margins(logits,target)
    return base+.25*misses+.10*joining


class Instances(CachedDataset):
    """Use the same lossless image cache and nearest-neighbor native instance grid."""

    def __init__(self,dataset,split,rows,cache):
        super().__init__(dataset,'AR',split,512,cache_root=cache)
        self.rows = rows
        self.instances = {}

    def __getitem__(self,index):
        item = super().__getitem__(index)
        row = self.rows[index]
        native = self.instances.get(row['mask_uri'])
        if native is None:
            source = np.load(self.source(row['mask_uri']),allow_pickle=False)
            if source.shape!=(1024,1024) or np.any(source<0) or int(source.max())>=1000:
                raise ValueError('原始活动区实例网格或编号不符合冻结训练协议')
            native = np.array(Image.fromarray(source.astype(np.int32)).resize((512,512),Image.Resampling.NEAREST),
                              dtype=np.int16,copy=True)
            if not np.array_equal(native>0,item['semantic_mask'][0].numpy()>0):
                raise ValueError('原实例和现行训练前景存在缩放差异')
            self.instances[row['mask_uri']] = native
        item['semantic_mask'] = torch.from_numpy(native[None])
        return item


def pending(score):
    return {k:score[k] for k in ('matched','unmatched','unmatched_references')}


def compare_rows(control, proposed, cases):
    if control.keys()!=proposed.keys():
        raise ValueError('配对逐图名单不同')
    return [dict(uri=uri,
                 gained=sorted(matched_ids(proposed[uri])-matched_ids(control[uri])),
                 lost=sorted(matched_ids(control[uri])-matched_ids(proposed[uri])),
                 complete_recovered=sorted(n for n in matched_ids(proposed[uri]) if (uri,n) in cases),
                 extra_delta=proposed[uri]['unmatched']-control[uri]['unmatched'])
            for uri in control]


def run(dataset, study, corpus, package, archive, missed, output, cache):
    configure_environment()
    cv2.setNumThreads(1)
    frozen = read(study/'protocol.json')
    old = read(study/'summary.json')
    ensemble = read(corpus/'summary.json')
    source = read(archive/'s42/summary.json')
    origin = read(archive/'s42/protocol.json')
    quiet = read(archive/'quiet/summary.json')
    missed_source = read(missed/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (old,ensemble,source,quiet,missed_source))
            or old['protocol_sha256']!=digest(study/'protocol.json') or frozen['manifest_sha256']!=manifest
            or origin['manifest_sha256']!=manifest or source['rows_sha256']!=digest(archive/'s42/rows.json')
            or missed_source['cases_sha256']!=digest(missed/'cases.json')
            or quiet['rows_sha256']!=digest(archive/'quiet/rows.json')
            or ensemble['rows_sha256']['hold']!=digest(corpus/'hold.json')):
        raise ValueError('只允许原训练留出图和开发对照')
    run_id = 'AR-A0-s42'
    model,card = load_model(package,device='cpu')
    del model
    if card['id']!=run_id or card['weights_sha256']!=quiet['package_sha256']:
        raise ValueError('初始化权重必须与先前相同')
    train_raw = SegmentationDataset(dataset,'AR','train')
    records = {r['uri']:r for r in train_raw.rows}
    used = frozen['selection']['images']['targeted']
    hold_index = {r['uri']:r['scores'][run_id] for r in read(corpus/'hold.json')}
    if len(set(used))!=384 or len(hold_index)!=96 or set(used)&hold_index.keys():
        raise ValueError('训练与留出必须采用先前互斥名单')
    train = Instances(dataset,'train',[records[uri] for uri in used],cache)
    hold = Instances(dataset,'train',[records[uri] for uri in sorted(hold_index)],cache)
    dev = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    dev_baseline = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(archive/'s42/rows.json')}
    if set(dev_baseline)!={r['uri'] for r in dev.rows} or len(dev)!=276:
        raise ValueError('开发范围发生变化')
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    code = {name:digest(Path(__file__).with_name(name)) for name in ('ar_instance_objective.py','ar_weak_view_finetune.py',
                                                                    'ar_boundary_finetune.py','ar_bfloat16.py')}
    protocol = {'code':code,'manifest_sha256':manifest,'cohort_sha256':digest(study/'protocol.json'),
                'training_uris':used,'hold_uris':sorted(hold_index),'weights_sha256':card['weights_sha256'],
                'prior_sha256':digest(archive/'s42/summary.json'),'quiet_sha256':digest(archive/'quiet/summary.json'),
                'size':512,'epochs':EPOCHS,'effective_batch':EFFECTIVE_BATCH,'lr':LR,'seed':SEED,
                'instance_target':COVERAGE_TARGET,'bridge_kernel':BRIDGE_KERNEL,'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('实例损失对照的输入或配置改变')
    atomic_json(plan,protocol)
    evaluations = {'hold':(hold,hold_index,[]),'development':(dev,dev_baseline,read(archive/'quiet/rows.json'))}
    results = {}
    for arm in ARMS:
        folder = output/arm
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            return progress(output,'paused',arm)
        config = {'id':f'AR-{arm}-s{SEED}','category':'AR','model':'unet','size':512,'width':32,
                  'loss':arm,'ar_precision_policy':POLICY,'seed':SEED,'micro_batch':2,
                  'effective_batch':EFFECTIVE_BATCH,'min_epochs':EPOCHS,'max_epochs':EPOCHS,
                  'experiment_sha256':digest(plan),'objective':arm}
        if read(folder/'status.json',{}).get('state')!='completed':
            progress(output,'training',arm)
            with training_adapter(train,hold,package,card,code,lut):
                engine.loss_value = loss
                state = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
            if state.get('state')!='completed':
                return progress(output,state['state'],arm)
        results[arm] = {}
        for part,(data,baseline,quiet_cases) in evaluations.items():
            progress(output,'evaluating',arm,split=part)
            dest = folder if part=='development' else folder/part
            if part=='hold' and not (dest/'last.pt').exists():
                dest.mkdir(parents=True,exist_ok=True)
                (dest/'last.pt').hardlink_to(folder/'last.pt')
                atomic_json(dest/'identity.json',read(folder/'identity.json'))
                atomic_json(dest/'status.json',read(folder/'status.json'))
            if digest(dest/'last.pt')!=digest(folder/'last.pt'):
                raise ValueError('训练留出和开发必须使用同一检查点')
            report = read(dest/'development.json')
            if not report:
                report = evaluate(dest,data,package,lut,baseline,quiet_cases,dev)
            if (report['checkpoint_sha256']!=digest(dest/'last.pt')
                    or report['rows_sha256']!=digest(dest/'development-rows.json')
                    or report['quiet_rows_sha256']!=digest(dest/'quiet-rows.json')):
                raise ValueError('已缓存报告身份不符')
            results[arm][part] = report
        append(ROOT/'out/training-20261112-v2','development','AR 区域覆盖训练',
                f'{arm} 完成 {results[arm]["development"]["actual_updates"]} 次更新，结果 {pending(results[arm]["development"]["score"])}。')
    a,b = (results[key] for key in ARMS)
    fixed = source['results']['contrast_stronger']['score']
    held,developed = (gate(a[part]['score'],b[part]['score']) for part in evaluations)
    same_quiet = b['development']['quiet_candidate_images']<=quiet['enhanced_images_with_candidates']
    prior = {(r['uri'],r['reference']) for r in read(missed/'cases.json')}
    records = [{r['uri']:r['score'] for r in read(output/name/'development-rows.json')} for name in ARMS]
    paired = compare_rows(*records,prior)
    stats = Counter({key:sum(len(r[key]) for r in paired) for key in ('gained','lost','complete_recovered')})
    atomic_json(output/'paired.json',paired)
    summary = {'state':'completed','results':results,'paired':dict(stats),'historic_baseline':fixed,
               'passes_gate':held and developed and same_quiet and gate(fixed,b['development']['score']),
               'paired_sha256':digest(output/'paired.json'),'quiet_no_increase':same_quiet,'test_accessed':False,
               'deployed':False,'updated_utc':now(),'protocol_sha256':digest(plan)}
    atomic_json(output/'summary.json',summary)
    progress(output,'completed')
    return summary


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','study','corpus','package','archive','missed','output'):
        p.add_argument('--'+key,type=Path,required=True)
    p.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            progress(args.output,'failed',error=str(error))
            raise
