"""Test whether shared co-registered SHARP coverage protects AR fragment joins."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch

from .ar_candidate_field_evidence import training_pool
from .ar_fragment_candidate import native_candidates
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME, review
from .ar_protected_merge import gate
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_sharp_split_identity import relation
from .ar_training_coverage import validate_field
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


def run(dataset, candidate, consensus, physical, sharp, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    experiment = read(consensus/'summary.json')
    identity = read(consensus/'protocol.json')
    development = read(sharp/'summary.json')
    version = read(candidate/'candidate.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(x['test_accessed'] for x in (experiment,identity,development,version))
            or identity['candidate_sha256']!=digest(candidate/'candidate.json') or version['data_sha256']!=manifest
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or experiment['rows_sha256']['hold']!=digest(consensus/'hold.json')
            or experiment['protocol_sha256']!=digest(consensus/'protocol.json')
            or digest(sharp/'rows.json')!=development['rows_sha256']):
        raise ValueError('冻结来源不一致')
    held = read(consensus/'hold.json')
    tasks = [x for x in held if x['geometry_pairs']]
    if len(held)!=96 or len(tasks)!=9 or any(len(x['geometry_pairs'])!=1 for x in tasks):
        raise ValueError('必须保持同一套留出归组规则')
    pools,receipts = training_pool(physical,manifest)
    plan={'code_sha256':digest(__file__),'data_sha256':manifest,'candidate_sha256':digest(candidate/'candidate.json'),
          'original_hold_sha256':experiment['rows_sha256']['hold'],'sharp_pilot_sha256':digest(sharp/'summary.json'),
          'physical_sources':receipts,'pairs':{x['uri']:x['geometry_pairs'][0]['ids'] for x in tasks},
          'rule':'Only keep a proposed join if both components are each covered >=50% by the same single, co-registered SHARP track.',
          'scope':'Offline. No as-of availability assumed. Fixed 96 held training images and threshold.',
          'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('归属筛查协议已冻结')
    atomic_json(path,plan)
    sha=digest(path)
    data=SegmentationDataset(dataset,'AR','train')
    index={r['uri']:r for r in data.rows}

    def patch_source(row):
        uri=row['uri']
        stamp=datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        folder=output/'sources'/stamp.strftime('%Y%m%d_%H%M%S')
        try:
            records,notice=intake(stamp,folder,True)
        except (OSError,ValueError,KeyError) as exc:
            records,notice=[],{'error':str(exc)}
        return stamp,folder,records,notice

    with ThreadPoolExecutor(max_workers=4) as executor:
        packages=dict(zip((r['uri'] for r in tasks),executor.map(patch_source,tasks),strict=True))
    model,card=load_model(package,device='cpu')
    aux,_=load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('锚点权重变化')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    rows=[]
    limits=Resources()
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        model,aux=model.cuda().eval(),aux.cuda().eval()
        for n,row in enumerate(tasks,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('归属对照在图像边界暂停')
            uri=row['uri']
            stamp,folder,registered_patches,notice=packages[uri]
            response=output/'checks'/f'{n:02}.json'
            checked=read(response)
            if not checked:
                base=pools['train'].get(uri)
                if base is None:
                    local=folder/'base'
                    previous=read(local/'receipt.json')
                    base=previous or review(data,index[uri],'train',local,None)
                    atomic_json(local/'receipt.json',base)
                    base={**base,'folder':local}
                links=[[],[]]
                proof=[]
                ids=row['geometry_pairs'][0]['ids']
                if base['state']=='display_alignment_supported':
                    raw=base['source']
                    _,header,_,_=checked_frame(base['folder']/raw['filename'],raw,stamp)
                    grid=validate_field(base)
                    with Image.open(data.source(uri)) as image:
                        native,_=native_candidates(image,model,aux,version['display_lut'],card['config']['size'],'cuda')
                    ref=np.load(data.source(index[uri]['mask_uri']),allow_pickle=False)
                    if pair_regions(native>0,ref,'AR')!=row['baseline']:
                        raise ValueError('留出候选的逐图身份改变')
                    components=[native==i for i in ids]
                    if not all(x.any() for x in components):
                        raise ValueError('待核验候选缺少原像素')
                    for patch in registered_patches:
                        try:
                            field,stats=evaluate_patch(patch,folder,grid,header,base['registration'],True)
                        except (OSError,ValueError,KeyError) as exc:
                            stats={'state':'invalid','reason':str(exc)}
                        proof.append(stats)
                        if stats['state']=='co_registered':
                            for c,items in zip(components,links,strict=True):
                                value=float((c&field).sum()/c.sum())
                                if value:
                                    items.append({'harp':patch['metadata']['HARPNUM'],'candidate_fraction':value})
                state=relation(links) if any(links) else base['state'] if base['state']!='display_alignment_supported' else 'no_candidate_support'
                checked={'uri':uri,'ids':ids,'links':links,'state':state,'accepted':state=='same_track',
                         'source':notice,'registration':base['state'],'patch_states':proof,'protocol_sha256':sha}
                atomic_json(response,checked)
            if checked['uri']!=uri or checked['protocol_sha256']!=sha:
                raise ValueError('留出稿源变化')
            rows.append(checked)
            atomic_json(output/'progress.json',{'state':'evaluating','processed':n,'total':len(tasks),'resource':limits.sample()})
    accepted={r['uri'] for r in rows if r['accepted']}
    rule=[x['arms']['geometry'] if x['uri'] in accepted else {'score':x['baseline'],'gained':[],'lost':[]} for x in held]
    baseline=totals([r['baseline'] for r in held])
    final=totals([r['score'] for r in rule])
    gains=sum(len(r['gained']) for r in rule)
    losses=sum(len(r['lost']) for r in rule)
    atomic_json(output/'rows.json',rows)
    result={'state':'completed','images':len(held),'joins_before':len(tasks),'joins_after':len(accepted),
            'baseline':baseline,'geometry':experiment['hold']['arms']['geometry'],'result':final,
            'gained':gains,'lost':losses,'passed':not losses and gate(baseline,final),
            'rows_sha256':digest(output/'rows.json'),'protocol_sha256':sha,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed'})
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','candidate','consensus','physical','sharp','package','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
