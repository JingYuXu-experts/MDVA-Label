"""Repeat the frozen fragment pipeline, changing only the fine-tuning seed."""
import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from . import reviewed_train as engine
from .ar_candidate_consensus import regions
from .ar_fragment_transfer import assess, disjoint_fallback
from .ar_instance_guard import components, protect
from .ar_instance_objective import Instances, loss, training_adapter
from .ar_local_fragment_replay import bridges, combine
from .ar_protected_merge import RADIUS, gate
from .ar_small_extent_guard import checked_model
from .ar_three_view_select import as_mask
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


@torch.inference_mode()
def evaluate(dataset, package, folder, epochs, lut, reference_rows, status):
    checkpoint = folder/'last.pt'
    weight_hash = digest(checkpoint)
    model,card = checked_model(package,checkpoint,weight_hash,epochs)
    base,_ = load_model(package,device='cuda')
    data = SegmentationDataset(dataset,'AR','validation')
    expected = {r['uri']: r for r in reference_rows}
    if len(data.rows)!=276 or {r['uri'] for r in data.rows}!=set(expected):
        raise ValueError('开发图与已冻结的276张不一致')
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    resource = Resources()
    output = []
    for index,row in enumerate(data.rows,1):
        if (folder/'PAUSE').exists() or (folder.parent/'PAUSE').exists():
            raise InterruptedError('已暂停复验')
        target = folder/'rows'/f'{index:03}.json'
        entry = read(target)
        if entry is None:
            with Image.open(data.source(row['uri'])) as image:
                view = image.convert('L').point(lut)
            p,q = [predict(net,view,card['config']['size'],'cuda') for net in (base,model)]
            anchors,_ = protect(components(regions(p,kernel)),components(regions(q,kernel)),p,extra=True)
            before = as_mask(anchors)
            mapped,edges = bridges(before,p,q,None)
            _,primary = combine(mapped,edges['prediction'],24,'prediction')
            _,short = combine(mapped,edges['distance'],8,'distance')
            actions = disjoint_fallback(primary,short)
            ref = np.load(data.source(row['mask_uri']),allow_pickle=False)
            baseline = pair_regions(before,ref,'AR')
            result = assess(before,ref,baseline,actions)
            entry = {'uri':row['uri'],'date':row['date'],'baseline':baseline,'result':result,
                     'joins':actions,'weights_sha256':weight_hash}
            atomic_json(target,entry)
        if entry['uri']!=row['uri'] or entry['weights_sha256']!=weight_hash:
            raise ValueError('逐图缓存身份变化')
        output.append(entry)
        if index%16==0:
            status('evaluating',processed=index,total=len(data.rows),resource=resource.sample())
    old = totals([r['baseline'] for r in output])
    new = totals([r['result']['score'] for r in output])
    lost = sum(len(r['result']['lost']) for r in output)
    atomic_json(folder/'development.json',output)
    return {'baseline':old,'score':new,'gained':sum(len(r['result']['gained']) for r in output),'lost':lost,
            'passes_paired_gate':gate(old,new) and not lost,'weights_sha256':weight_hash,
            'rows_sha256':digest(folder/'development.json'),'resource':resource.sample()}


def run(dataset,training,package,archive,trial,output):
    configure_environment()
    cv2.setNumThreads(1)
    origin = read(training/'protocol.json')
    frozen = read(trial/'summary.json')
    plan = read(trial/'protocol.json')
    seeded = read(training/'instance_coverage/identity.json')['config']
    manifest = digest(dataset/'manifest-hashes.json')
    source = read(archive/'s42/protocol.json')
    if (frozen['accepted']!=['with_short_fallback'] or frozen['state']!='completed'
            or any(r['test_accessed'] for r in (origin,frozen,plan,source))
            or any(r['manifest_sha256']!=manifest for r in (origin,plan,source))
            or frozen['protocol_sha256']!=digest(trial/'protocol.json')
            or frozen['development_sha256']!=digest(trial/'development.json')
            or seeded['experiment_sha256']!=digest(training/'protocol.json')
            or plan['code_sha256']!=digest(Path(__file__).with_name('ar_fragment_transfer.py'))
            or any(digest(Path(__file__).with_name(k))!=v for k,v in origin['code'].items())
            or seeded['seed']!=17):
        raise ValueError('复验起点、清单或规则发生变化')
    _,card = load_model(package,device='cpu')
    if card['id']!='AR-A0-s42' or card['weights_sha256']!=origin['weights_sha256']:
        raise ValueError('须沿用同一初始权重')
    protocol = {'seeds':[42,2026],'code_sha256':digest(__file__),'source_sha256':digest(training/'protocol.json'),
                'transfer_sha256':digest(trial/'summary.json'),'archive_sha256':digest(archive/'s42/protocol.json'),
                'pipeline_code':{n:digest(Path(__file__).with_name(n)) for n in (
                    'ar_fragment_transfer.py','ar_local_fragment_replay.py','ar_instance_guard.py','reviewed_train.py')},
                'comparison':'Each seed versus its own unjoined mask and the original absolute benchmark.',
                'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('复验协议已冻结')
    atomic_json(path,protocol)
    lookup = {r['uri']:r for r in SegmentationDataset(dataset,'AR','train').rows}
    train,hold = [Instances(dataset,'train',[lookup[u] for u in origin[key]],DEFAULT_CACHE)
                  for key in ('training_uris','hold_uris')]
    lut = source['display_luts'][source['arms'].index('contrast_stronger')]
    reference_rows = read(trial/'development.json')
    results = {}
    for seed in protocol['seeds']:
        folder = output/f's{seed}'
        def status(state,**details):
            atomic_json(output/'progress.json',{'state':state,'seed':seed,'pid':os.getpid(),
                                                'updated_utc':now(),**details})
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            status('paused')
            return
        config = {**seeded,'seed':seed,'id':f'AR-instance_coverage-s{seed}','experiment_sha256':digest(path)}
        if read(folder/'status.json',{}).get('state')!='completed':
            status('training')
            with training_adapter(train,hold,package,card,origin['code'],lut):
                engine.loss_value = loss
                state = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
            if state['state']!='completed':
                status(state['state'])
                return
        if read(folder/'identity.json')['config']!=config:
            raise ValueError('权重配置与当前种子不一致')
        with exclusive(ROOT/'.mdva/training-gpu.lock'):
            status('evaluating')
            torch.cuda.set_per_process_memory_fraction(.73)
            result = evaluate(dataset,package,folder,origin['epochs'],lut,reference_rows,status)
        result['passes_original_gate'] = gate(frozen['development']['baseline'],result['score'])
        results[str(seed)] = result
        atomic_json(folder/'result.json',result)
    report = {'state':'completed','results':results,'protocol_sha256':digest(path),'test_accessed':False,
              'deployed':False,'both_replicate':all(r['passes_paired_gate'] and r['passes_original_gate']
                                                   for r in results.values()),'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    status('completed')
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','package','archive','trial','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'paused' if isinstance(exc,InterruptedError) else 'failed',
                                                     'error':str(exc),'updated_utc':now()})
            raise
