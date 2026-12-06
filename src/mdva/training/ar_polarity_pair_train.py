"""Train a balanced signed-view experiment and compare the unchanged inference pipeline."""
import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from . import reviewed_train as engine
from .ar_fragment_candidate import native_candidates
from .ar_instance_objective import loss,training_adapter
from .ar_piece_coverage_train import StreamingInstances
from .ar_polarity_equivariance import reverse_internal_polarity
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path
from .train import load_checkpoint


class AlternatingViews(StreamingInstances):
    epoch=0

    def __getitem__(self,index):
        item=super().__getitem__(index)
        if (index+self.epoch)%2:
            with Image.open(self.source(self.rows[index]['uri'])) as source:
                view=reverse_internal_polarity(source).resize((512,512),Image.Resampling.BILINEAR)
            item['image']=torch.from_numpy(np.array(view,dtype=np.float32)[None]/255.)
        return item


def paired_summary(rows):
    original=totals([r['baseline'] for r in rows])
    scores={'native':totals([r['native'] for r in rows]),'reversed':totals([r['reversed'] for r in rows])}
    previous=[matched_ids(r['baseline']) for r in rows]
    normal=[matched_ids(r['native']) for r in rows]
    flipped=[matched_ids(r['reversed']) for r in rows]
    loss=sum(len(a-b) for a,b in zip(previous,normal,strict=True))
    gained=sum(len(b-a) for a,b in zip(previous,normal,strict=True))
    return {'baseline':original,'scores':scores,'gained':gained,'lost':loss,
            'native_only_matches':sum(len(a-b) for a,b in zip(normal,flipped,strict=True)),
            'reversed_only_matches':sum(len(b-a) for a,b in zip(normal,flipped,strict=True))}


def run(dataset,training,package,candidate,transfer,reversal,output):
    configure_environment()
    cv2.setNumThreads(1)
    old=read(training/'protocol.json')
    original=read(training/'instance_coverage/identity.json')['config']
    version=read(candidate/'candidate.json')
    frozen,change=read(transfer/'summary.json'),read(reversal/'summary.json')
    manifest=digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (old,version,frozen,change))
            or old['manifest_sha256']!=manifest or version['data_sha256']!=manifest
            or version['source_sha256']!=digest(transfer/'summary.json')
            or original['experiment_sha256']!=digest(training/'protocol.json')
            or change['protocol_sha256']!=digest(reversal/'protocol.json')
            or read(reversal/'protocol.json')['baseline_sha256']!=digest(transfer/'summary.json')
            or frozen['development_sha256']!=digest(transfer/'development.json')
            or any(digest(Path(__file__).with_name(n))!=sha for n,sha in (old['code']|version['code']).items())):
        raise ValueError('预注册对照和固定权重被改动')
    paths={k:digest(Path(__file__).with_name(k)) for k in (
        'ar_polarity_pair_train.py','ar_polarity_equivariance.py','ar_piece_coverage_train.py')}
    plan={'code':paths,'seed':old['seed'],'updates':192,'original_sha256':digest(training/'protocol.json'),
          'benchmark_sha256':digest(transfer/'summary.json'),'reversal_sha256':digest(reversal/'summary.json'),
          'change':'All training examples alternate native and sign-reversed display before resize.',
          'hold_gate':'Gains positive, no lost original match, and no rise in unmatched. Use original images for decisions.',
          'test_accessed':False,'deployed':False}
    path=output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('配对训练规则发生变化')
    atomic_json(path,plan)
    i_hash=digest(path)
    folder=output/'alternating'
    def status(state,**details):
        atomic_json(output/'progress.json',{'state':state,'pid':os.getpid(),'updated_utc':now(),**details})
    base,card=load_model(package,device='cpu')
    if card['weights_sha256']!=old['weights_sha256'] or card['weights_sha256']!=version['anchor_sha256'] or old['seed']!=17:
        raise ValueError('初始权重或种子不一致')
    train=SegmentationDataset(dataset,'AR','train')
    lookup={r['uri']:r for r in train.rows}
    fit,hold=old['training_uris'],old['hold_uris']
    if len(set(fit))!=384 or len(set(hold))!=96 or set(fit)&set(hold):
        raise ValueError('样本或留出组变化')
    if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
        return status('paused')
    cfg={**original,'id':'AR-polarity-pair-s17','experiment_sha256':i_hash}
    lut=version['display_lut']
    if read(folder/'status.json',{}).get('state')!='completed':
        status('training')
        training_data=AlternatingViews(dataset,[lookup[u] for u in fit])
        validation_data=StreamingInstances(dataset,[lookup[u] for u in hold])
        with training_adapter(training_data,validation_data,package,card,old['code']|paths,lut):
            loader=engine.loader_for
            def use_epoch(data,config,epoch,micro_batch):
                if data is training_data:
                    training_data.epoch=epoch
                return loader(data,config,epoch,micro_batch)
            engine.loader_for=use_epoch
            engine.loss_value=loss
            state=engine.train(cfg,dataset,folder,resume=(folder/'last.pt').exists())
        if state['state']!='completed':
            return status(state['state'])
        del training_data,validation_data
    checkpoint=load_checkpoint(folder/'last.pt')
    if (checkpoint['identity']!=read(folder/'identity.json') or checkpoint['identity']['config']!=cfg
            or checkpoint['epoch']!=4 or {int(s['step'].item()) for s in checkpoint['optimizer']['state'].values()}!={192}):
        raise ValueError('更新预算不完整')
    aux,_=load_model(package,device='cpu')
    aux.load_state_dict(checkpoint['model'])
    del checkpoint
    outcome={}
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        resources=Resources()
        for name in ('hold','development'):
            pool=train if name=='hold' else SegmentationDataset(dataset,'AR','validation')
            index={r['uri']:r for r in pool.rows}
            expected={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/(name+'.json'))}
            if set(expected)!=(set(hold) if name=='hold' else set(index)) or totals(list(expected.values()))!=frozen[name]['arms']['with_short_fallback']['score']:
                raise ValueError('冻结的对照逐图范围不一致')
            rows=[]
            for n,(uri,s) in enumerate(expected.items(),1):
                if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
                    return status('paused')
                cache=output/name/f'{n:03}.json'
                found=read(cache)
                if found is None:
                    with Image.open(pool.source(uri)) as image:
                        normal=image.convert('L')
                    ref=np.load(pool.source(index[uri]['mask_uri']),allow_pickle=False)
                    scores={}
                    for k,view in (('native',normal),('reversed',reverse_internal_polarity(normal))):
                        native,_=native_candidates(view,base,aux,lut,512,'cuda')
                        scores[k]=pair_regions(native>0,ref,'AR')
                    found={'uri':uri,'baseline':s,'identity_sha256':i_hash,**scores}
                    atomic_json(cache,found)
                if found['identity_sha256']!=i_hash or found['uri']!=uri:
                    raise ValueError('已经记录的病例归属其他实验')
                rows.append(found)
                if n%16==0 or n==len(expected):
                    status('evaluating',split=name,processed=n,total=len(expected),resource=resources.sample())
            result=paired_summary(rows)
            original_score,new=result['baseline'],result['scores']['native']
            result['eligible']=(result['gained']>0 and result['lost']==0 and new['unmatched']<=original_score['unmatched']
                                if name=='hold' else gate(original_score,new) and result['lost']==0)
            if name in change and change[name]:
                base_compare=change[name]['arms']['reverse_only']
                result['baseline_native_only_matches']=base_compare['lost']
                result['baseline_reversed_only_matches']=base_compare['gained']
            outcome[name]=result
            atomic_json(output/(name+'.json'),rows)
            if not result['eligible']:
                break
    summary={'state':'completed','results':outcome,'passed':outcome.get('development',{}).get('eligible',False),
             'weights_sha256':digest(folder/'last.pt'),'protocol_sha256':i_hash,
             'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    status('completed')
    return summary


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','training','package','candidate','transfer','reversal','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as err:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(err),'updated_utc':now()})
            raise
