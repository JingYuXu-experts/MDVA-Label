"""Change only the supervised training image domain to the frozen inference LUT."""
import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from . import reviewed_train as engine
from .ar_fragment_candidate import native_candidates
from .ar_instance_objective import Instances,loss,training_adapter
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path
from .train import load_checkpoint


class InferenceDomainImages:
    def __init__(self,original,lut):
        self.original = original
        self.rows = original.rows
        self.lut = lut

    def __len__(self):
        return len(self.rows)

    def __getitem__(self,index):
        row = self.original[index]
        with Image.open(self.original.source(self.rows[index]['uri'])) as image:
            view = image.convert('L').point(self.lut).resize((512,512),Image.Resampling.BILINEAR)
        row['image'] = torch.from_numpy(np.asarray(view,dtype=np.float32)[None]/255.)
        return row


def run(dataset,training,package,candidate,transfer,output):
    configure_environment()
    cv2.setNumThreads(1)
    orig = read(training/'protocol.json')
    original_config = read(training/'instance_coverage/identity.json')['config']
    earlier = read(transfer/'summary.json')
    version = read(candidate/'candidate.json')
    receipt = read(candidate/'summary.json')
    if (any(r['test_accessed'] for r in (orig,earlier,version,receipt)) or orig['seed']!=17
            or receipt['version_sha256']!=digest(candidate/'candidate.json')
            or version['source_sha256']!=digest(transfer/'summary.json')
            or original_config['experiment_sha256']!=digest(training/'protocol.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json') or version['data_sha256']!=orig['manifest_sha256']
            or any(digest(Path(__file__).with_name(n))!=sha for n,sha in (orig['code']|version['code']).items())):
        raise ValueError('推理链、训练协议、起始权重或数据身份不同')
    plan = {'code_sha256':digest(__file__),'original_training_sha256':digest(training/'protocol.json'),
            'control_sha256':digest(transfer/'summary.json'),'frozen_candidate_sha256':receipt['version_sha256'],
            'seed':17,'epochs':4,'training_images':384,'effective_updates':192,
            'change':'Apply frozen inference LUT to every native training image before resize; unchanged validation loader.',
            'hold_gate':'No lost reference; total unmatched and missed nonincreasing; at least one strict decrease.',
            'test_accessed':False,'deployed':False}
    plan_path = output/'protocol.json'
    if plan_path.exists() and read(plan_path)!=plan:
        raise ValueError('域匹配对照规则已冻结')
    atomic_json(plan_path,plan)
    def status(state,**details):
        atomic_json(output/'progress.json',{'state':state,'pid':os.getpid(),'updated_utc':now(),**details})
    if (output/'PAUSE').exists():
        status('paused')
        return
    folder = output/'matched_domain'
    config = {**original_config,'id':'AR-input-domain-s17','experiment_sha256':digest(plan_path)}
    lut = version['display_lut']
    base,card = load_model(package,device='cpu')
    if (card['weights_sha256']!=orig['weights_sha256'] or card['weights_sha256']!=version['anchor_sha256']
            or len(set(orig['training_uris']))!=384 or len(set(orig['hold_uris']))!=96
            or set(orig['training_uris'])&set(orig['hold_uris']) or config['max_epochs']!=4 or config['effective_batch']!=8):
        raise ValueError('同预算训练条件变化')
    train = SegmentationDataset(dataset,'AR','train')
    by_uri = {r['uri']:r for r in train.rows}
    if read(folder/'status.json',{}).get('state')!='completed':
        status('preparing')
        train_raw,hold = [Instances(dataset,'train',[by_uri[u] for u in orig[key]],DEFAULT_CACHE)
                          for key in ('training_uris','hold_uris')]
        status('training')
        code = {**orig['code'],'ar_input_domain_pair.py':plan['code_sha256']}
        with training_adapter(InferenceDomainImages(train_raw,lut),hold,package,card,code,lut):
            engine.loss_value = loss
            state = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
        if state['state']!='completed':
            status(state['state'])
            return
        del train_raw,hold
    checkpoint = load_checkpoint(folder/'last.pt')
    if (checkpoint['identity']!=read(folder/'identity.json') or checkpoint['identity']['config']!=config
            or checkpoint['epoch']!=4 or {int(s['step'].item()) for s in checkpoint['optimizer']['state'].values()}!={192}):
        raise ValueError('实际训练更新数或权重身份不符')
    aux,_ = load_model(package,device='cpu')
    aux.load_state_dict(checkpoint['model'])
    del checkpoint
    results = {}
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux = base.cuda().eval(),aux.cuda().eval()
        resource = Resources()
        for split in ('hold','development'):
            frozen = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/(split+'.json'))}
            data = train if split=='hold' else SegmentationDataset(dataset,'AR','validation')
            items = {r['uri']:r for r in data.rows}
            if set(frozen)!=(set(orig['hold_uris']) if split=='hold' else set(items)) or totals(list(frozen.values()))!=earlier[split]['arms']['with_short_fallback']['score']:
                raise ValueError('评估名单与对照成绩未复现')
            rows = []
            for idx,(uri,before) in enumerate(frozen.items(),1):
                if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
                    status('paused')
                    return
                with Image.open(data.source(uri)) as image:
                    ids,_ = native_candidates(image,base,aux,lut,512,'cuda')
                ref = np.load(data.source(items[uri]['mask_uri']),allow_pickle=False)
                score = pair_regions(ids>0,ref,'AR')
                a,b = matched_ids(before),matched_ids(score)
                rows.append({'uri':uri,'baseline':before,'score':score,'gained':sorted(b-a),'lost':sorted(a-b)})
                if idx%16==0:
                    status('evaluating',part=split,processed=idx,total=len(frozen),resource=resource.sample())
            result = totals([r['score'] for r in rows])
            baseline = totals(list(frozen.values()))
            gained,lost = (sum(len(r[k]) for r in rows) for k in ('gained','lost'))
            results[split] = {'baseline':baseline,'score':result,'gained':gained,'lost':lost}
            atomic_json(output/(split+'.json'),rows)
            if split=='hold' and (lost or result['unmatched']>baseline['unmatched']
                                   or not (gained or result['unmatched']<baseline['unmatched'])):
                break
    passed = 'development' in results and gate(results['development']['baseline'],results['development']['score'])
    report = {'state':'completed','results':results,'proceed':passed,'weights_sha256':digest(folder/'last.pt'),
              'protocol_sha256':digest(plan_path),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    status('completed')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','package','candidate','transfer','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc),'updated_utc':now()})
            raise
