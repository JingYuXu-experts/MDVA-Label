"""Test filtering candidates no stronger than disk-radius-matched controls on train holdout."""
from pathlib import Path
from collections import Counter
import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch
from .ar_extra_hourly import OUT
from .ar_hourly_concentration import contrast
from .ar_physical_growth import D,N,R,C,P,index,K
from .ar_fragment_candidate import native_candidates
from .ar_candidate_field_evidence import training_pool
from .ar_training_coverage import validate_field
from .ar_island_identity import identity_map,evaluate_groups
from .ar_fragment_residuals import overlap_table
from .ar_protected_merge import matched_ids,gate
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import configure_environment,digest,exclusive,Resources

def run():
    configure_environment()
    dest=OUT/'contrast-hold'
    protocol={'code':digest(__file__),'contrast_code':digest(Path(__file__).with_name('ar_hourly_concentration.py')),
              'hold_sha256':digest(N/'hold.json'),'threshold':1.0,'weak_reference':'candidate p95 no higher than median of at least six controls',
              'source':'training hold only','no_final_test':True}
    if (dest/'protocol.json').exists() and read(dest/'protocol.json')!=protocol:raise ValueError('留出复算协议变化')
    atomic_json(dest/'protocol.json',protocol)
    data=SegmentationDataset(D,'AR','train');registry=index(data.rows)
    pool,_=training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    version=read(C/'candidate.json');guards=index(read(R/'ar-sharp-guard-hold-01/rows.json'))
    assert digest(C/'auxiliary.safetensors')==version['auxiliary_sha256']
    torch.cuda.set_per_process_memory_fraction(.73)
    model,card=load_model(P,device='cpu');aux,_=load_model(P,device='cpu')
    assert card['weights_sha256']==version['anchor_sha256']
    aux.load_state_dict(load_file(str(C/'auxiliary.safetensors'),device='cpu'))
    model,aux=model.cuda().eval(),aux.cuda().eval()
    rows=[];limits=Resources()
    for prior in read(N/'hold.json'):
        u=prior['uri'];base=prior['score'];score=base;weak=[];ratios=[]
        if u in pool['train']:
            frame=pool['train'][u];field=validate_field(frame);dx,dy,_=frame['registration']['adjustment_xy_scale']
            with Image.open(data.source(u)) as img:
                native=native_candidates(img,model,aux,version['display_lut'],card['config']['size'],'cuda')[0]
            pairs=[guards[u]['ids']] if guards.get(u,{}).get('accepted') else []
            labels=identity_map(int(native.max()),pairs+prior['added'])[native]
            truth=np.load(data.source(registry[u]['mask_uri']),allow_pickle=False)
            if evaluate_groups(overlap_table(labels,truth,None),[])!=base:raise ValueError('原始轮廓或旧结果无法逐图复现')
            for i in range(1,int(labels.max())+1):
                con=contrast(labels,labels==i,field,(511.5+dx,511.5+dy))
                ratios.append(con['ratio'])
                if con['ratio'] is not None and con['ratio']<=1:weak.append(i)
            if weak:
                kept=[0]+[i for i in range(1,int(labels.max())+1) if i not in weak]
                out=np.zeros(int(labels.max())+1,dtype=np.uint16);out[kept]=np.arange(len(kept))
                score=evaluate_groups(overlap_table(out[labels],truth,None),[])
        rows.append({'uri':u,'old':base,'score':score,'ratios':ratios,'removed':weak,
                     'lost':sorted(matched_ids(base)-matched_ids(score)),'gained':sorted(matched_ids(score)-matched_ids(base))})
    old,new=(totals([r[k] for r in rows]) for k in ['old','score'])
    loss=sum(len(r['lost']) for r in rows)
    atomic_json(dest/'rows.json',rows)
    atomic_json(dest/'summary.json',dict(images=len(rows),baseline=old,result=new,removed=sum(len(r['removed']) for r in rows),
                losses=loss,pass_gate=not loss and gate(old,new),resource=limits.sample(),rows_sha256=digest(dest/'rows.json')))
    print(old['matched'],new['matched'],old['unmatched'],new['unmatched'],loss)
if __name__=='__main__':
    with exclusive(Path('.mdva/training-gpu.lock')),torch.inference_mode():run()

