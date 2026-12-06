"""Probe current AR coverage of measured compact cores without using manual labels."""
import argparse
from collections import Counter
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch

from .ar_fragment_candidate import native_candidates
from .ar_fresh_compact_cores import compact_core
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import SIZE,sample
from .ar_new_reference_intake import REGISTRATION,render
from .ar_weak_contrast_replay import ROOT
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


MODES=('linear_500','asinh_review')


def probe_mask(candidate,core):
    left,top=core['offset']
    mask=core['cut']
    candidates=candidate[top:top+mask.shape[0],left:left+mask.shape[1]][mask]
    covered=candidates[candidates>0]
    count=np.bincount(covered)
    return {'core_pixels':len(candidates),'covered':len(covered),'coverage':len(covered)/len(candidates),
            'single_candidate_coverage':int(count.max(initial=0))/len(candidates)}


def view(field,mode):
    if mode=='asinh_review':
        return Image.fromarray(render(field))
    value=np.clip(np.nan_to_num(field,nan=0.),-500.,500.)
    gray=np.rint((value+500)*.255).astype(np.uint8)
    gray[~np.isfinite(field)]=255
    return Image.fromarray(gray)


def run(dataset,fresh,compact,candidate,package,output):
    configure_environment()
    cv2.setNumThreads(1)
    release,study,record=read(candidate/'candidate.json'),read(compact/'summary.json'),read(compact/'protocol.json')
    if (any(v['test_accessed'] for v in (release,study,record))
            or read(fresh/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or release['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or record['source_sha256']!=digest(fresh/'summary.json')
            or study['catalog_sha256']!=digest(compact/'catalog.json')
            or release['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')):
        raise ValueError('必须回读原始观测和冻结研究模型')
    plan={'source_sha256':digest(compact/'summary.json'),'candidate_sha256':digest(candidate/'candidate.json'),
          'mode':list(MODES),'label_scope':'measured cores, zero hand-built boundaries',
          'code_sha256':digest(__file__),'test_accessed':False,'deployed':False}
    file=output/'protocol.json'
    if file.exists() and read(file)!=plan:
        raise ValueError('探查规则改动')
    atomic_json(file,plan)
    base,card=load_model(package,device='cpu')
    aux,_=load_model(package,device='cpu')
    if card['weights_sha256']!=release['anchor_sha256']:
        raise ValueError('锚点权重不同')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    yy,xx=np.mgrid[:SIZE,:SIZE]
    rows=[]
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        limits=Resources()
        for f in read(compact/'catalog.json')['frames']:
            source=f['source']
            stamp=datetime.strptime(source['nominal_tai'],'%Y%m%d_%H%M%S')
            root=fresh if stamp.hour==12 else compact
            raw,_,grid,when=checked_frame(root/'fits'/f['observation_group']/source['filename'],source,stamp)
            if when!=datetime.fromisoformat(f['utc']):
                raise ValueError('观测时间变化')
            field=sample(raw,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],xx,yy)
            core=compact_core(field,f['center_xy'])
            if core is None or core['area']!=f['measurements']['area'] or abs(core['field_p95']-f['measurements']['absolute_field_p95_gauss'])>1e-6:
                raise ValueError('实测核心无法复现')
            comparison={}
            for mode in MODES:
                mask,_=native_candidates(view(field,mode),base,aux,release['display_lut'],card['config']['size'],'cuda')
                comparison[mode]=probe_mask(mask,core)
            rows.append({'id':f['id'],'core_physical_measurement':f['measurements'],'views':comparison})
        resources=limits.sample()
    if len(rows)!=study['frames']:
        raise ValueError('复核样本不足')
    stats={}
    for mode in MODES:
        values=[r['views'][mode] for r in rows]
        stats[mode]=dict(Counter(tag for v in values for tag in [
            'zero_overlap' if v['covered']==0 else 'single_candidate_covers_most' if v['single_candidate_coverage']>=.75 else 'partial']))
    atomic_json(output/'rows.json',rows)
    result={'state':'completed','images':len(rows),'rates':stats,'resource':resources,
            'scope':'Core occupancy on two display mappings. No region truth, recognition metric, or threshold selection.',
            'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for k in ('dataset','fresh','compact','candidate','package','output'):
        p.add_argument('--'+k,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
