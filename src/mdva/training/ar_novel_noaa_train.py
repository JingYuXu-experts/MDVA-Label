"""Compare matched weak-region additions using the frozen AR inference pipeline."""
import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from . import reviewed_train as engine
from .ar_fragment_candidate import native_candidates
from .ar_grouped_cohorts import observation_groups
from .ar_instance_objective import loss,training_adapter
from .ar_piece_coverage_train import StreamingInstances
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path
from .train import load_checkpoint


ARMS=('matched_control','targeted')


def summary(rows,other):
    old,new=(totals([r[k] for r in rows]) for k in (other,'score'))
    paired=[(matched_ids(r[other]),matched_ids(r['score'])) for r in rows]
    gained=sum(len(b-a) for a,b in paired)
    lost=sum(len(a-b) for a,b in paired)
    return {'baseline':old,'score':new,'gained':gained,'lost':lost,'passes':gate(old,new)}


def run(dataset,training,package,candidate,transfer,cohort,output):
    configure_environment()
    cv2.setNumThreads(1)
    selection,old,version,benchmark=(read(p) for p in (cohort/'summary.json',training/'protocol.json',
        candidate/'candidate.json',transfer/'summary.json'))
    prior_cfg=read(training/'instance_coverage/identity.json')['config']
    manifest=digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (selection,old,version,benchmark))
            or any(r['manifest_sha256']!=manifest for r in (selection,old))
            or version['data_sha256']!=manifest
            or selection['training_protocol_sha256']!=digest(training/'protocol.json')
            or prior_cfg['experiment_sha256']!=digest(training/'protocol.json')
            or version['source_sha256']!=digest(transfer/'summary.json')
            or benchmark['development_sha256']!=digest(transfer/'development.json')
            or any(digest(Path(__file__).with_name(n))!=sha for n,sha in (old['code']|version['code']).items())):
        raise ValueError('继承的数据、权重来源或最强对照片发生变化')
    design=selection['selection']
    hold=set(design['hold'])
    train=SegmentationDataset(dataset,'AR','train')
    records={r['uri']:r for r in train.rows}
    fit={k:design['base']+design[k] for k in ARMS}
    changed=set(design['targeted'])|set(design['matched_control'])
    fit_ids=set().union(*fit.values())
    groups=({r['uri'] for r in g} for g in observation_groups(train.rows))
    if (any(len(a)!=384 or len(set(a))!=384 or not set(a)<=records.keys() for a in fit.values())
            or len(changed)!=2*selection['replacements'] or len(hold)!=96 or hold!=set(old['hold_uris'])
            or any(group&hold and group&fit_ids for group in groups)):
        raise ValueError('训练名单不等量，或与同日期及活动区留出组重叠')
    code={n:digest(Path(__file__).with_name(n)) for n in ('ar_novel_noaa_train.py','ar_piece_coverage_train.py')}
    plan={'code':code,'selection_sha256':digest(cohort/'summary.json'),
          'benchmark_sha256':digest(transfer/'summary.json'),'train_protocol_sha256':digest(training/'protocol.json'),
          'change':'Replace 25 examples in a shared 359-image core; compare composition only.',
          'optimizer_updates':192,'seed':17,'hold_gate':'Target beats control with no rise in unmatched, does not lose frozen matches, and improves counts.',
          'test_accessed':False,'deployed':False}
    path=output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('等预算配对规则发生变化')
    atomic_json(path,plan)
    identity=digest(path)
    base,card=load_model(package,device='cpu')
    if card['weights_sha256']!=old['weights_sha256'] or card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('起始模型不匹配')
    del base
    lut=version['display_lut']

    def status(state,**details):
        atomic_json(output/'progress.json',{'state':state,'pid':os.getpid(),'updated_utc':now(),**details})

    for arm,uris in fit.items():
        folder=output/arm
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            return status('paused',arm=arm)
        cfg={**prior_cfg,'id':f'AR-novel-noaa-{arm}-s17','experiment_sha256':identity}
        if read(folder/'status.json',{}).get('state')!='completed':
            status('training',arm=arm)
            examples=StreamingInstances(dataset,[records[u] for u in uris])
            validation=StreamingInstances(dataset,[records[u] for u in design['hold']])
            with training_adapter(examples,validation,package,card,old['code']|code,lut):
                engine.loss_value=loss
                state=engine.train(cfg,dataset,folder,resume=(folder/'last.pt').exists())
            if state['state']!='completed':
                return status(state['state'],arm=arm)
            del examples,validation
        checkpoint=load_checkpoint(folder/'last.pt')
        if (checkpoint['identity']!=read(folder/'identity.json') or checkpoint['identity']['config']!=cfg
                or checkpoint['epoch']!=4 or {int(s['step'].item()) for s in checkpoint['optimizer']['state'].values()}!={192}):
            raise ValueError('对照两组必须具有相同的优化步数')
        del checkpoint

    results={}
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        anchor,_=load_model(package,device='cpu')
        models={}
        for arm in ARMS:
            aux,_=load_model(package,device='cpu')
            aux.load_state_dict(load_checkpoint(output/arm/'last.pt')['model'])
            models[arm]=aux.cuda().eval()
        anchor=anchor.cuda().eval()
        resources=Resources()
        for part in ('hold','development'):
            original={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/(part+'.json'))}
            dataset_part=train if part=='hold' else SegmentationDataset(dataset,'AR','validation')
            lookup={r['uri']:r for r in dataset_part.rows}
            if set(original)!=(hold if part=='hold' else set(lookup)) or totals(list(original.values()))!=benchmark[part]['arms']['with_short_fallback']['score']:
                raise ValueError('最强保护对照和逐图范围不一致')
            rows=[]
            for n,(uri,s) in enumerate(original.items(),1):
                if (output/'PAUSE').exists():
                    return status('paused',split=part)
                file=output/part/f'{n:03}.json'
                row=read(file)
                if row is None:
                    ref=np.load(dataset_part.source(lookup[uri]['mask_uri']),allow_pickle=False)
                    with Image.open(dataset_part.source(uri)) as image:
                        mask_a,_=native_candidates(image,anchor,models[ARMS[0]],lut,512,'cuda')
                        mask_b,_=native_candidates(image,anchor,models[ARMS[1]],lut,512,'cuda')
                    row={'uri':uri,'identity_sha256':identity,'production':s,
                         'control':pair_regions(mask_a>0,ref,'AR'),'score':pair_regions(mask_b>0,ref,'AR')}
                    atomic_json(file,row)
                if row['uri']!=uri or row['identity_sha256']!=identity:
                    raise ValueError('结果缓存归属其他实验')
                rows.append(row)
                if n%16==0 or n==len(original):
                    status('evaluating',split=part,processed=n,total=len(original),resource=resources.sample())
            control,baseline=(summary(rows,k) for k in ('control','production'))
            if part=='hold':
                qualified=(baseline['gained']>0 and not baseline['lost']
                           and baseline['score']['unmatched']<=min(control['baseline']['unmatched'],baseline['baseline']['unmatched'])
                           and baseline['score']['matched']>control['baseline']['matched'])
            else:
                qualified=baseline['passes'] and not baseline['lost'] and control['passes']
            atomic_json(output/(part+'.json'),rows)
            results[part]={'versus_control':control,'versus_frozen':baseline,'eligible':qualified,
                           'rows_sha256':digest(output/(part+'.json'))}
            if not qualified:
                break
    report={'state':'completed','results':results,'passed':results.get('development',{}).get('eligible',False),
            'checkpoints':{a:digest(output/a/'last.pt') for a in ARMS},
            'protocol_sha256':identity,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    status('completed')
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','package','candidate','transfer','cohort','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
