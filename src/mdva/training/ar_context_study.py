"""Evaluate a full-disk context block against the controlled full-cohort AR U-Net."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
import torch

from . import reviewed_train as engine
from . import ar_context_model
from .ar_bfloat16 import architecture as unet
from .ar_grouped_data_study import BATCH, DRAW_COUNT, EPOCHS, FixedDrawDataset, cohort_uris, controlled_engine, inputs
from .ar_protected_merge import RADIUS, gate, matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .journal import append, read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ROOT = Path(__file__).resolve().parents[3]
LOG = ROOT/'out/training-20261112-v2'


def preflight():
    """Check exact shared initialization and candidate training with synthetic input."""
    engine.seed_all(17)
    config = {'model':'unet','category':'AR','width':32,'ar_precision_policy':ar_context_model.POLICY}
    control,_ = unet(config)
    engine.seed_all(17)
    candidate,meta = ar_context_model.architecture(config)
    if not all(torch.equal(control.state_dict()[k],v) for k,v in candidate.base.state_dict().items()):
        raise ValueError('骨干初始化与配对控制组不一致')
    image = torch.linspace(0.,1.,64*64).reshape(1,1,64,64)
    with torch.no_grad():
        if not torch.equal(control(image),candidate(image)):
            raise ValueError('零初始化上下文改变了初始预测')
    result = candidate(image)
    target = (image > .7).float()
    engine.loss_value(result,target,'bce').backward()
    gradient = candidate.context.out.weight.grad
    if gradient is None or not torch.isfinite(gradient).all() or not torch.count_nonzero(gradient):
        raise ValueError('全局上下文分支没有可学习梯度')
    with torch.no_grad():
        # Use the full 512-input bottleneck grid and give the identity-started
        # projection a non-zero weight solely for checking long-range reach.
        candidate.context.out.weight.fill_(.01)
        silent = torch.zeros(1,512,32,32)
        remote = silent.clone()
        remote[:,:,-4:,-4:] = 1.
        if torch.equal(candidate.context(remote)[...,0,0],candidate.context(silent)[...,0,0]):
            raise ValueError('远端区域未传递到全日面上下文')
    control_count = sum(p.numel() for p in control.parameters())
    return {'state':'verified','cpu_shape':list(result.shape),'control_parameters':control_count,
            'candidate_parameters':meta['parameters'],'identical_shared_weights':True,
            'identical_initial_logits':True,'nonzero_context_gradient':True,'full_grid_remote_reach':True,
            'reference':meta['reference'],
            'candidate_code_sha256':digest(ar_context_model.__file__),'test_accessed':False}


def controlled_artifacts(grouped, protected, previous, dataset):
    cohort = inputs(grouped,dataset)
    grouped_protocol = read(grouped/'training-protocol.json')
    progress = read(grouped/'summary.json',{})
    control = grouped/'cohort-100'
    status = read(control/'status.json',{})
    if progress.get('state')!='completed' or status.get('state')!='completed' or status['completed_epoch']!=EPOCHS:
        raise ValueError('三组样本量训练和开发评价须先完成')
    if grouped_protocol['cohorts_sha256']!=digest(grouped/'cohorts.json') or grouped_protocol['data']!=engine.data_identity(dataset):
        raise ValueError('样本量实验协议和输入身份不一致')
    result = read(control/'development.json')
    protected_report = read(protected/'summary.json')
    audit = read(previous/'summary.json')
    path_rows = (control/'development-rows.json',protected/'rows.json',previous/'rows.json')
    reports = (result,protected_report,audit)
    if any(r['test_accessed'] or r['rows_sha256']!=digest(p) for r,p in zip(reports,path_rows,strict=True)):
        raise ValueError('开发逐图结果身份不一致或接触测试集')
    if result['checkpoint_sha256']!=digest(control/'last.pt') or result['protocol_sha256']!=digest(grouped/'training-protocol.json'):
        raise ValueError('全量对照检查点或协议身份错误')
    checkpoint = engine.load_checkpoint(control/'last.pt')
    config = read(control/'identity.json')['config']
    if checkpoint['identity']['config']!=config or checkpoint['epoch']!=EPOCHS:
        raise ValueError('全量对照与训练终点身份错误')
    required = {'seed':17,'model':'unet','category':'AR','size':512,'width':32,'effective_batch':BATCH,
                'max_epochs':EPOCHS,'min_epochs':EPOCHS,'cohort_percent':100}
    if any(config.get(k)!=v for k,v in required.items()) or grouped_protocol['draws_per_epoch']!=DRAW_COUNT:
        raise ValueError('对照组需要使用等更新的全量配置')
    return cohort,config,checkpoint['micro_batch'],reports,path_rows


def evaluate(validation, model_paths, previous_rows):
    from .ar_context_model import architecture as context_unet

    cv2.setNumThreads(1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = {row['uri']:{'uri':row['uri'],'date':row['date'],'trials':{},'targets':previous_rows[row['uri']]}
            for row in validation.rows}
    update_counts = {}
    with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        monitor = Resources('cuda')
        for name,path,factory in zip(('unet','context'),model_paths,(unet,context_unet),strict=True):
            checkpoint = engine.load_checkpoint(path)
            model,_ = factory(checkpoint['identity']['config'])
            model.load_state_dict(checkpoint['model'])
            model = model.cuda().eval()
            steps = {int(s['step'].item()) for s in checkpoint['optimizer']['state'].values()}
            if len(steps)!=1:
                raise ValueError('无法确定一致的实际优化步数')
            update_counts[name] = steps.pop()
            for i,row in enumerate(validation.rows):
                item = validation[i]['image'][None].cuda()
                with torch.autocast('cuda',dtype=torch.float16):
                    logits = model(item)
                reference = np.load(validation.source(row['mask_uri']),allow_pickle=False)
                probabilities = torch.nn.functional.interpolate(logits.float().sigmoid(),size=reference.shape,
                    mode='bilinear',align_corners=False)[0,0].cpu().numpy()
                if not np.isfinite(probabilities).all():
                    raise ValueError('候选概率含非有限值')
                mask = probabilities>=.5
                closed = mask | (cv2.morphologyEx(mask.astype(np.uint8),cv2.MORPH_CLOSE,kernel)>0)
                rows[row['uri']]['trials'].update({name:pair_regions(mask,reference,'AR'),
                       f'{name}_short_gap':pair_regions(closed,reference,'AR')})
                if i%16==0:
                    monitor.sample()
            del model
        return list(rows.values()),update_counts,monitor.sample()


def analyze(rows, control_rows, protected_rows, update_counts):
    expected = {row['uri']:row for row in control_rows}
    protected = {row['uri']:row for row in protected_rows}
    if len(rows)!=276 or {row['uri'] for row in rows}!=expected.keys() or expected.keys()!=protected.keys():
        raise ValueError('开发评价队列不一致')
    for row in rows:
        if row['trials']['unet']!=expected[row['uri']]['score']:
            raise ValueError('同一全量对照检查点未复现原始逐图分数')
        row['trials']['historical_short_gap'] = protected[row['uri']]['trial']['short_gap']['score']
        original = matched_ids(row['trials']['unet'])
        for label in ('context','context_short_gap'):
            matched = matched_ids(row['trials'][label])
            row[f'{label}_change_vs_unet'] = {'gained':sorted(matched-original),'lost':sorted(original-matched)}
    summary = {}
    for name in rows[0]['trials']:
        errors = Counter()
        for row in rows:
            found = matched_ids(row['trials'][name])
            for ref in row['targets']:
                if ref['reference'] in found:
                    errors[ref['reason']] += 1
        summary[name] = {**totals([r['trials'][name] for r in rows]),'recovered_by_original_miss_type':dict(errors)}
    decisions = {}
    best_controls = ('unet_short_gap','historical_short_gap')
    for name in ('context','context_short_gap'):
        same_postprocessing = 'unet' if name=='context' else 'unet_short_gap'
        decisions[name] = {'same_processing_gate':gate(summary[same_postprocessing],summary[name]),
                           'production_gates':{k:gate(summary[k],summary[name]) for k in best_controls}}
    accurate_budget = len(set(update_counts.values()))==1
    return summary, decisions, (accurate_budget and any(
        d['same_processing_gate'] and all(d['production_gates'].values()) for d in decisions.values()))


def run(dataset, grouped, protected, previous, study, cache):
    configure_environment()
    study = output_path(study,dataset)
    cohort,pair_config,micro_batch,reports,paths = controlled_artifacts(grouped,protected,previous,dataset)
    cpu = preflight()
    protocol = {'preflight':cpu,'full_cohort_sha256':digest(grouped/'cohorts.json'),
                'control_checkpoint_sha256':reports[0]['checkpoint_sha256'],
                'parents_rows_sha256':[r['rows_sha256'] for r in reports],
                'data':engine.data_identity(dataset), 'cache':{split:digest(cache/f'AR-{split}-512'/'manifest.json')
                          for split in ('train','validation')},
                'code':{n:digest(Path(__file__).with_name(n)) for n in ('ar_context_study.py','ar_context_model.py',
                    'ar_grouped_data_study.py','ar_precision.py','ar_bfloat16.py','fast_data.py','recognition_approximate_audit.py')},
                'paired_config':pair_config,'comparison_micro_batch':micro_batch,'test_accessed':False}
    file = study/'protocol.json'
    if file.exists() and read(file)!=protocol:
        raise ValueError('模型对照协议已冻结，修改须另建目录')
    atomic_json(file,protocol)
    if (study/'summary.json').exists():
        result = read(study/'summary.json')
        if result['protocol_sha256']!=digest(file) or result['rows_sha256']!=digest(study/'rows.json'):
            raise ValueError('已完成架构结果身份不一致')
        return result
    folder = study/'candidate'
    if (folder/'PAUSE').exists():
        return read(folder/'status.json',{'state':'paused'})
    validation = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    state = read(folder/'status.json',{})
    if state.get('state')!='completed' or state.get('completed_epoch')!=EPOCHS:
        full = CachedDataset(dataset,'AR','train',512,cache_root=cache)
        training = FixedDrawDataset(full,cohort_uris(cohort,'100'))
        config = {**pair_config,'id':'AR-full-disk-context-s17','architecture_protocol_sha256':digest(file),
                  'micro_batch':micro_batch}
        with controlled_engine(training,validation,protocol):
            engine.architecture = ar_context_model.architecture
            state = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
    if state.get('state')!='completed' or state['completed_epoch']!=EPOCHS:
        return state
    if engine.load_checkpoint(folder/'last.pt')['micro_batch']!=micro_batch:
        raise ValueError('候选批次回退导致与控制组不再同条件')
    old = {r['uri']:r['miss_details'] for r in read(paths[2])}
    rows,updates,resource = evaluate(validation,(grouped/'cohort-100/last.pt',folder/'last.pt'),old)
    metrics,decisions,eligible = analyze(rows,read(paths[0]),read(paths[1]),updates)
    atomic_json(study/'rows.json',rows)
    result = {'state':'completed','images':len(rows),'results':metrics,'seed':17,
              'actual_updates':updates,'same_actual_updates':len(set(updates.values()))==1,
              'decisions':decisions,'eligible_for_seed_replication':eligible,'resource':resource,
              'protocol_sha256':digest(file),'rows_sha256':digest(study/'rows.json'),
              'candidate_sha256':digest(folder/'last.pt'),'updated_utc':now(),'test_accessed':False,'released':False}
    atomic_json(study/'summary.json',result)
    append(LOG,'development','AR 全日面上下文架构对照完成',
           f'全量U-Net匹配 {metrics["unet"]["matched"]} 处，上下文候选匹配 {metrics["context"]["matched"]} 处。',
           run_id='AR-full-disk-context-s17',details={'report':str(study/'summary.json'),'next_seeds_eligible':eligible})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('preflight','run'))
    for name in ('dataset','grouped','protected','previous','study'):
        parser.add_argument('--'+name,type=Path)
    parser.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = parser.parse_args()
    if args.command=='preflight':
        print(preflight(),flush=True)
    else:
        for name in ('dataset','grouped','protected','previous','study'):
            if getattr(args,name) is None:
                parser.error('run requires --'+name)
        study = output_path(args.study,args.dataset)
        with exclusive(study/'study.lock'):
            print(run(args.dataset,args.grouped,args.protected,args.previous,study,args.cache),flush=True)
