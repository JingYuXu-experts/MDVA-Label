"""Test a small-reference outline loss with the frozen per-instance training budget."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import torch
from torch.nn import functional as F

from . import reviewed_train as engine
from .ar_instance_objective import Instances, compare_rows, loss as instance_loss
from .ar_precision import POLICY
from .ar_protected_merge import gate, matched_ids
from .ar_weak_view_finetune import EFFECTIVE_BATCH, EPOCHS, LR, ROOT, SEED, evaluate, progress, training_adapter
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .inference import load_model
from .journal import read
from .runtime import configure_environment, digest, exclusive, now, output_path


OUTER, INNER = 13, 3
SMALL_TRAIN_PIXELS = 64
PENALTY = .20
ARM = 'small_extent'


def outline_support(target):
    """Return the region of a small reference's contour where spill is measured."""
    labels = target.long()
    flat = labels.flatten(1)
    area = flat.new_zeros((len(labels), int(labels.amax().item())+1)).scatter_add_(
        1, flat, torch.ones_like(flat))
    sizes = area.gather(1,flat).reshape_as(labels)
    foreground = labels>0
    small = foreground&(sizes<SMALL_TRAIN_PIXELS)
    other = foreground&~small
    near = F.max_pool2d(small.float(),OUTER,1,OUTER//2)>0
    boundary = F.max_pool2d(small.float(),INNER,1,INNER//2)>0
    near_other = F.max_pool2d(other.float(),OUTER,1,OUTER//2)>0
    return near&~boundary&~near_other&~foreground


def loss(logits,target,_kind):
    support = outline_support(target)
    spill = (logits.float().sigmoid().square()*support).sum()/support.sum().clamp_min(1)
    return instance_loss(logits,target,'instance_coverage')+PENALTY*spill


def small_matches(rows,evaluated):
    return sum(int(k) in matched_ids(evaluated[row['uri']])
               for row in rows for k,count in row['mask_statistics']['pixels'].items()
               if int(k)>0 and count<4*SMALL_TRAIN_PIXELS)


def run(dataset, previous, extent, package, archive, guard, output, cache):
    configure_environment()
    cv2.setNumThreads(1)
    frozen = read(previous/'protocol.json')
    report = read(previous/'summary.json')
    diagnosis = read(extent/'summary.json')
    source = read(archive/'s42/summary.json')
    origin = read(archive/'s42/protocol.json')
    quiet = read(archive/'quiet/summary.json')
    protection = read(guard/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (report,diagnosis,source,quiet,protection))
            or any(r['manifest_sha256']!=manifest for r in (frozen,origin))
            or report['protocol_sha256']!=digest(previous/'protocol.json')
            or (frozen['size'],frozen['epochs'],frozen['effective_batch'],frozen['lr'],frozen['seed'])!=
               (512,EPOCHS,EFFECTIVE_BATCH,LR,SEED)
            or diagnosis['small_regions_sha256']!=digest(extent/'small-regions.json')
            or diagnosis['causes'].get('candidate_outline_too_wide',0)<=diagnosis['causes'].get('no_overlap',0)
            or source['rows_sha256']!=digest(archive/'s42/rows.json')
            or quiet['rows_sha256']!=digest(archive/'quiet/rows.json')):
        raise ValueError('固定训练对照、评估范围或小目标证据不符')
    _,card = load_model(package,device='cpu')
    if card['weights_sha256']!=frozen['weights_sha256']:
        raise ValueError('必须沿用同一起始权重')
    raw = SegmentationDataset(dataset,'AR','train')
    by_uri = {r['uri']:r for r in raw.rows}
    train_ids,hold_ids = frozen['training_uris'],frozen['hold_uris']
    if len(set(train_ids))!=384 or len(set(hold_ids))!=96 or set(train_ids)&set(hold_ids):
        raise ValueError('必须沿用同一训练和留出名单')
    train = Instances(dataset,'train',[by_uri[u] for u in train_ids],cache)
    hold = Instances(dataset,'train',[by_uri[u] for u in hold_ids],cache)
    dev = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    if len(dev)!=276:
        raise ValueError('独立开发图数量变化')
    control = report['results']['instance_coverage']
    previous_run = previous/'instance_coverage'
    baseline = {}
    for name, data in (('hold',hold),('development',dev)):
        parent = previous_run/'hold' if name=='hold' else previous_run
        path = parent/'development-rows.json'
        if (control[name]['rows_sha256']!=digest(path)
                or control[name]['checkpoint_sha256']!=digest(parent/'last.pt')
                or control[name]['actual_updates']!=EPOCHS*len(train)//EFFECTIVE_BATCH):
            raise ValueError('旧对照逐图结果或训练预算变化')
        baseline[name] = {r['uri']:r['score'] for r in read(path)}
        if baseline[name].keys()!={r['uri'] for r in data.rows}:
            raise ValueError('两组必须逐图配对')
    code = {p:digest(Path(__file__).with_name(p)) for p in (
        'ar_small_extent_training.py','ar_instance_objective.py','ar_weak_view_finetune.py',
        'ar_boundary_finetune.py','ar_bfloat16.py')}
    spec = {'code':code,'manifest_sha256':manifest,'source_protocol_sha256':digest(previous/'protocol.json'),
            'evidence_sha256':digest(extent/'summary.json'),'guard_sha256':digest(guard/'summary.json'),
            'initialization_sha256':card['weights_sha256'],'epochs':EPOCHS,'seed':SEED,'micro_batch':2,
            'effective_batch':EFFECTIVE_BATCH,'lr':LR,'outer':OUTER,'inner':INNER,'penalty':PENALTY,
            'small_training_grid_pixels':SMALL_TRAIN_PIXELS,'test_accessed':False}
    protocol = output/'protocol.json'
    if protocol.exists() and read(protocol)!=spec:
        raise ValueError('实验协议改变，需要新目录')
    atomic_json(protocol,spec)
    if (output/'PAUSE').exists():
        return progress(output,'paused',ARM)
    folder = output/ARM
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    config = {'id':f'AR-small-extent-s{SEED}','category':'AR','model':'unet','size':512,'width':32,
              'loss':ARM,'ar_precision_policy':POLICY,'seed':SEED,'micro_batch':2,
              'effective_batch':EFFECTIVE_BATCH,'min_epochs':EPOCHS,'max_epochs':EPOCHS,
              'experiment_sha256':digest(protocol),'objective':ARM}
    if read(folder/'status.json',{}).get('state')!='completed':
        progress(output,'training',ARM)
        with training_adapter(train,hold,package,card,code,lut):
            engine.loss_value = loss
            status = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
        if status['state']!='completed':
            return progress(output,status['state'],ARM)
    evaluated, paired = {}, {}
    for name,data in (('hold',hold),('development',dev)):
        if (output/'PAUSE').exists():
            return progress(output,'paused',ARM)
        dest = folder/'hold' if name=='hold' else folder
        if name=='hold' and not (dest/'last.pt').exists():
            dest.mkdir(parents=True,exist_ok=True)
            (dest/'last.pt').hardlink_to(folder/'last.pt')
            for filename in ('identity.json','status.json'):
                atomic_json(dest/filename,read(folder/filename))
        if digest(dest/'last.pt')!=digest(folder/'last.pt'):
            raise ValueError('留出和开发需同一检查点')
        progress(output,'evaluating',ARM,split=name)
        value = read(dest/'development.json')
        if value is None:
            value = evaluate(dest,data,package,lut,baseline[name],
                             read(archive/'quiet/rows.json') if name=='development' else [],dev)
        if (value['checkpoint_sha256']!=digest(dest/'last.pt')
                or value['rows_sha256']!=digest(dest/'development-rows.json')
                or value['quiet_rows_sha256']!=digest(dest/'quiet-rows.json')):
            raise ValueError('轮廓对照输出指纹变化')
        after = {r['uri']:r['score'] for r in read(dest/'development-rows.json')}
        if set(after)!=set(baseline[name]):
            raise ValueError('配对样本范围不同')
        paired[name] = compare_rows(baseline[name],after,set())
        evaluated[name] = {'result':value,'baseline':control[name]['score'],
                           'small_baseline':small_matches(data.rows,baseline[name]),'small_result':small_matches(data.rows,after)}
    old_held = protection['reports']['hold']['arms']['replace_and_supported']['score']
    old_development = protection['reports']['development']['arms']['replace_and_supported']['score']
    better = evaluated['development']['result']['score']
    held = evaluated['hold']['result']['score']
    passed = (gate(old_development,better) and held['matched']>=old_held['matched']
              and held['unmatched']<=old_held['unmatched']
              and evaluated['development']['result']['quiet_candidate_images']<=quiet['enhanced_images_with_candidates'])
    atomic_json(output/'paired.json',paired)
    result = {'state':'completed','evaluated':evaluated,'passed':passed,'strong_dev_comparator':old_development,
              'strong_hold_comparator':old_held,'paired_sha256':digest(output/'paired.json'),
              'protocol_sha256':digest(protocol),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    progress(output,'completed',ARM)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','previous','extent','package','archive','guard','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    parser.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            progress(args.output,'failed',ARM,error=str(error))
            raise
