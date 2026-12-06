"""Give separate annotated magnetic pieces equal coverage weight within each AR."""
import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects,label
import torch
from torch.nn import functional as F

from . import reviewed_train as engine
from .ar_fragment_candidate import native_candidates
from .ar_instance_objective import loss as instance_loss,training_adapter
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path
from .train import load_checkpoint


def piece_grid(ids):
    """Label only genuinely separated pieces of at least four pixels at training scale."""
    output=np.zeros_like(ids)
    offset=0
    for number,box in enumerate(find_objects(ids),1):
        if box is None:
            continue
        pieces,count=label(ids[box]==number)
        keep=np.bincount(pieces.ravel(),minlength=count+1)>=4
        keep[0]=False
        if keep.sum()<2:
            continue
        index=np.zeros(count+1,dtype=output.dtype)
        index[keep]=np.arange(offset+1,offset+int(keep.sum())+1)
        mapped=index[pieces]
        output[box][mapped>0]=mapped[mapped>0]
        offset+=int(keep.sum())
    return output


class StreamingInstances(SegmentationDataset):
    def __init__(self,dataset,rows):
        super().__init__(dataset,'AR','train',512)
        self.rows=rows

    def __getitem__(self,index):
        item=super().__getitem__(index)
        ids=item.pop('instance_mask')
        item['semantic_mask']=ids.to(torch.int16)[None]
        return item


class SeparatedPieces(StreamingInstances):
    def __getitem__(self,index):
        item=super().__getitem__(index)
        parts=piece_grid(item['semantic_mask'][0].numpy())
        item['semantic_mask']=torch.cat((item['semantic_mask'],torch.from_numpy(parts[None])),dim=0)
        return item


def piece_loss(logits,target,_kind):
    original=instance_loss(logits,target[:,:1],'instance_coverage')
    if target.shape[1]==1:
        return original
    parts=target[:,1].long().flatten(1)
    p=(2*logits[:,0].float()).sigmoid().flatten(1)
    bins=int(parts.max().item())+1
    area=p.new_zeros((len(parts),bins)).scatter_add(1,parts,torch.ones_like(p))[:,1:]
    coverage=p.new_zeros((len(parts),bins)).scatter_add(1,parts,p)[:,1:]/area.clamp_min(1)
    active=area>0
    return original+.25*(F.relu(.82-coverage).square()*active).sum()/active.sum().clamp_min(1)


def run(dataset,training,package,candidate,transfer,output):
    configure_environment()
    cv2.setNumThreads(1)
    orig=read(training/'protocol.json')
    original=read(training/'instance_coverage/identity.json')['config']
    comparison,version,receipt=[read(p/f) for p,f in ((transfer,'summary.json'),(candidate,'candidate.json'),(candidate,'summary.json'))]
    if (any(r['test_accessed'] for r in (orig,comparison,version,receipt)) or orig['seed']!=17
            or orig['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or version['data_sha256']!=orig['manifest_sha256']
            or version['source_sha256']!=digest(transfer/'summary.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json')
            or comparison['development_sha256']!=digest(transfer/'development.json')
            or original['experiment_sha256']!=digest(training/'protocol.json')
            or any(digest(Path(__file__).with_name(n))!=sha for n,sha in (orig['code']|version['code']).items())):
        raise ValueError('训练和推理必须沿用同一冻结版本')
    plan={'code_sha256':digest(__file__),'original_training_sha256':digest(training/'protocol.json'),
          'baseline_sha256':digest(transfer/'summary.json'),'native_candidate_sha256':receipt['version_sha256'],
          'seed':17,'budget_updates':192,'piece_min_pixels_512':4,'piece_loss_weight':.25,
          'loader':'Read each original pair using the same byte-exact bilinear and nearest-neighbor reproduction.',
          'decision':'Hold may tolerate at most one lost match, paired gain must at least double losses; no rise in unmatched. Development retains every established match.',
          'test_accessed':False,'deployed':False}
    path=output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('逐块监督规则已冻结')
    atomic_json(path,plan)

    def status(state,**details):
        atomic_json(output/'progress.json',{'state':state,'pid':os.getpid(),'updated_utc':now(),**details})

    folder=output/'pieces'
    if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
        return status('paused')
    base,card=load_model(package,device='cpu')
    if card['weights_sha256']!=orig['weights_sha256'] or card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('初始权重已变化')
    data=SegmentationDataset(dataset,'AR','train')
    rows={r['uri']:r for r in data.rows}
    fit,hold=orig['training_uris'],orig['hold_uris']
    if len(set(fit))!=384 or len(set(hold))!=96 or set(fit)&set(hold):
        raise ValueError('训练组或留出组不一致')
    config={**original,'id':'AR-piece-coverage-s17','experiment_sha256':digest(path)}
    lut=version['display_lut']
    if read(folder/'status.json',{}).get('state')!='completed':
        status('preparing')
        fit_set=SeparatedPieces(dataset,[rows[u] for u in fit])
        hold_set=StreamingInstances(dataset,[rows[u] for u in hold])
        status('training')
        code={**orig['code'],'ar_piece_coverage_train.py':plan['code_sha256']}
        with training_adapter(fit_set,hold_set,package,card,code,lut):
            engine.loss_value=piece_loss
            state=engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
        if state['state']!='completed':
            return status(state['state'])
        del fit_set,hold_set
    checkpoint=load_checkpoint(folder/'last.pt')
    if (checkpoint['identity']!=read(folder/'identity.json') or checkpoint['identity']['config']!=config
            or checkpoint['epoch']!=4 or {int(s['step'].item()) for s in checkpoint['optimizer']['state'].values()}!={192}):
        raise ValueError('四轮192次更新未完成')
    aux,_=load_model(package,device='cpu')
    aux.load_state_dict(checkpoint['model'])
    del checkpoint
    results={}
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        resources=Resources()
        for split in ('hold','development'):
            expected={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/(split+'.json'))}
            pool=data if split=='hold' else SegmentationDataset(dataset,'AR','validation')
            records={r['uri']:r for r in pool.rows}
            if set(expected)!=(set(hold) if split=='hold' else set(records)) or totals(list(expected.values()))!=comparison[split]['arms']['with_short_fallback']['score']:
                raise ValueError('固定评价清单变化')
            evidence=[]
            for n,(uri,baseline) in enumerate(expected.items(),1):
                if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
                    return status('paused')
                with Image.open(pool.source(uri)) as img:
                    native,_=native_candidates(img,base,aux,lut,card['config']['size'],'cuda')
                ref=np.load(pool.source(records[uri]['mask_uri']),allow_pickle=False)
                score=pair_regions(native>0,ref,'AR')
                before,after=matched_ids(baseline),matched_ids(score)
                evidence.append({'uri':uri,'score':score,'gained':sorted(after-before),'lost':sorted(before-after)})
                if n%16==0 or n==len(expected):
                    status('evaluating',split=split,processed=n,total=len(expected),resource=resources.sample())
            original=totals(list(expected.values()))
            score=totals([r['score'] for r in evidence])
            lost=sum(len(r['lost']) for r in evidence)
            gained=sum(len(r['gained']) for r in evidence)
            if split=='hold':
                eligible=lost<=1 and gained>=max(1,2*lost) and score['unmatched']<=original['unmatched']
            else:
                eligible=not lost and gate(original,score)
            dest=output/(split+'.json')
            atomic_json(dest,evidence)
            results[split]={'baseline':original,'score':score,'gained':gained,'lost':lost,'eligible':eligible,
                            'rows_sha256':digest(dest)}
            if not eligible:
                break
    result={'state':'completed','results':results,'test_accessed':False,'deployed':False,
            'passed':results.get('development',{}).get('eligible',False),'weights_sha256':digest(folder/'last.pt'),
            'protocol_sha256':digest(path),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    status('completed')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','package','candidate','transfer','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc),'updated_utc':now()})
            raise
