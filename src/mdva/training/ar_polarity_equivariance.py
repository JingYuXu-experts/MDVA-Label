"""Check AR geometry under a signed-display reversal without changing the original data."""
import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import binary_dilation,find_objects
import torch

from .ar_fragment_candidate import native_candidates
from .ar_hmi_registration import DISPLAY_RADIUS
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


ARMS=('add_high_signal','enlarge_supported','shape_consensus')


def reverse_internal_polarity(image):
    """Reverse sign about the neutral display level, leaving the exterior byte-exact."""
    pixels=np.asarray(image.convert('L'))
    h,w=pixels.shape
    y,x=np.ogrid[:h,:w]
    radius=np.hypot(x-(w-1)/2,y-(h-1)/2)
    weight=np.clip((DISPLAY_RADIUS-1-radius)/6,0,1)
    return Image.fromarray(np.rint(pixels+weight*(255.-2.*pixels)).astype(np.uint8))


def touches_other(canvas,box,cut,identity=0):
    y,x=box
    y0,x0=max(0,y.start-1),max(0,x.start-1)
    area=canvas[y0:y.stop+1,x0:x.stop+1]
    restricted=binary_dilation((area>0)&(area!=identity))
    return bool(np.any(restricted[y.start-y0:y.stop-y0,x.start-x0:x.stop-x0]&cut))


def retain_arms(original,reversed_ids,gray):
    """Separate new search from safe changes to existing independently placed candidates."""
    outputs={name:original.copy() for name in ARMS}
    counts=np.bincount(original.ravel())
    after_counts=np.bincount(reversed_ids.ravel())
    results={name:[] for name in ARMS}
    used=set()
    next_id=int(original.max())+1
    boundaries=find_objects(reversed_ids)
    for i in sorted(range(1,len(after_counts)),key=lambda k:(-after_counts[k],k)):
        box=boundaries[i-1]
        cut=reversed_ids[box]==i
        anchor=original[box]
        total=int(cut.sum())
        ids,area=np.unique(anchor[cut & (anchor>0)],return_counts=True)
        geometry=[box[0].start,box[0].stop,box[1].start,box[1].stop]
        signal=float(np.quantile(np.abs(gray[box][cut].astype(float)-127.5),.90))
        if len(ids)==0:
            result=outputs['add_high_signal']
            if total>=96 and signal>=40 and not touches_other(result,box,cut):
                result[box][cut]=next_id
                next_id+=1
                results['add_high_signal'].append({'kind':'add','box':geometry,'area':total,'signal':signal})
            continue
        if len(ids)!=1:
            continue
        k,common=int(ids[0]),int(area[0])
        anchor_area=int(counts[k])
        if k in used or common<.80*anchor_area or common<.55*total or signal<30:
            continue
        used.add(k)
        # Expansion cannot touch an unrelated existing candidate.
        enlarged=outputs['enlarge_supported']
        if total>anchor_area and total<=1.5*anchor_area and not touches_other(enlarged,box,cut,k):
            enlarged[box][cut]=k
            results['enlarge_supported'].append({'kind':'grow','anchor':k,'box':geometry,'area':total})
        strict=outputs['shape_consensus']
        if .85*anchor_area<=total<=1.2*anchor_area and not touches_other(strict,box,cut,k):
            strict[strict==k]=0
            strict[box][cut]=k
            results['shape_consensus'].append({'kind':'substitute','anchor':k,'box':geometry,'area':total})
    return outputs,results


def report(rows,names):
    original=totals([r['baseline'] for r in rows])
    arms={}
    for name in names:
        states=[r['arms'][name] for r in rows]
        score=totals([r['score'] for r in states])
        gained=sum(len(s['gained']) for s in states)
        lost=sum(len(s['lost']) for s in states)
        arms[name]={'score':score,'gained':gained,'lost':lost,'actions':sum(len(s['actions']) for s in states),
                    'passes_gate':gate(original,score) and not lost}
    return {'baseline':original,'arms':arms,'images':len(rows)}


def run(dataset,candidate,transfer,package,output):
    configure_environment()
    cv2.setNumThreads(1)
    version,receipt=read(candidate/'candidate.json'),read(candidate/'summary.json')
    baseline=read(transfer/'summary.json')
    if (any(x['test_accessed'] for x in (version,receipt,baseline))
            or version['source_sha256']!=digest(transfer/'summary.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or receipt['version_sha256']!=digest(candidate/'candidate.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or baseline['development_sha256']!=digest(transfer/'development.json')
            or any(digest(Path(__file__).with_name(n))!=v for n,v in version['code'].items())):
        raise ValueError('只接受冻结对照与原始磁图')
    identity={'code_sha256':digest(__file__),'baseline_sha256':digest(transfer/'summary.json'),
              'version_sha256':receipt['version_sha256'],'hold_sha256':digest(transfer/'hold.json'),
              'rule':'Sign reversed only within disk. Never drops proposals solely because of asymmetry.',
              'scope':'Training hold selection, then fixed development replay for arms with gain/no loss/unchanged unmatched.',
              'arms':list(ARMS),'test_accessed':False,'deployed':False}
    protocol=output/'protocol.json'
    if protocol.exists() and read(protocol)!=identity:
        raise ValueError('冻结假设已改变')
    atomic_json(protocol,identity)
    registered={r['uri']:r for r in read(candidate/'masks.json')}
    base,card=load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('初始化权重摘要改变')
    auxiliary,_=load_model(package,device='cpu')
    auxiliary.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))

    @torch.inference_mode()
    def replay(part,arms):
        pool=SegmentationDataset(dataset,'AR','train' if part=='hold' else 'validation')
        index={r['uri']:r for r in pool.rows}
        freeze={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/(part+'.json'))}
        if len(freeze)!=(96 if part=='hold' else 276) or totals(list(freeze.values()))!=baseline[part]['arms']['with_short_fallback']['score']:
            raise ValueError('评价名单与冻结对照不同')
        rows=[]
        for n,(uri,original) in enumerate(freeze.items(),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停极性对照')
            entry=output/part/f'{n:03}.json'
            evaluated=read(entry)
            if evaluated is None:
                with Image.open(pool.source(uri)) as picture:
                    shown=picture.convert('L')
                changed,_=native_candidates(reverse_internal_polarity(shown),base,auxiliary,lut,512,'cuda')
                if part=='development':
                    file=candidate/registered[uri]['asset']
                    if digest(file)!=registered[uri]['mask_sha256']:
                        raise ValueError('基准掩膜指纹变化')
                    with Image.open(file) as image:
                        frozen=np.array(image,dtype=np.uint16)
                else:
                    frozen,_=native_candidates(shown,base,auxiliary,lut,512,'cuda')
                alternatives,actions=retain_arms(frozen,changed,np.asarray(shown))
                ref=np.load(pool.source(index[uri]['mask_uri']),allow_pickle=False)
                if pair_regions(frozen>0,ref,'AR')!=original:
                    raise ValueError('基准逐图匹配未复现')
                runs={}
                old=matched_ids(original)
                for name in (*arms,'reverse_only'):
                    score=pair_regions(changed>0 if name=='reverse_only' else alternatives[name]>0,ref,'AR')
                    new=matched_ids(score)
                    runs[name]={'score':score,'gained':sorted(new-old),'lost':sorted(old-new),
                                'actions':actions.get(name,[])}
                evaluated={'uri':uri,'baseline':original,'arms':runs,'protocol_sha256':digest(protocol)}
                atomic_json(entry,evaluated)
            if evaluated['uri']!=uri or evaluated['protocol_sha256']!=digest(protocol):
                raise ValueError('已缓存磁图结果不一致')
            rows.append(evaluated)
            if n%16==0 or n==len(freeze):
                atomic_json(output/'progress.json',{'state':'evaluating','split':part,'processed':n,
                                                    'total':len(freeze),'resource':limits.sample()})
        atomic_json(output/(part+'.json'),rows)
        return report(rows,(*arms,'reverse_only'))

    lut=version['display_lut']
    limits=Resources()
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,auxiliary=base.cuda().eval(),auxiliary.cuda().eval()
        hold=replay('hold',ARMS)
        selected=[k for k in ARMS if hold['arms'][k]['gained'] and not hold['arms'][k]['lost']
                  and hold['arms'][k]['score']['unmatched']<=hold['baseline']['unmatched']]
        atomic_json(output/'hold-selection.json',{'selected':selected,**hold})
        development=replay('development',selected) if selected else None
    result={'state':'completed','hold':hold,'development':development,'selected':selected,
            'passed':[k for k in selected if development['arms'][k]['passes_gate']],
            'protocol_sha256':digest(protocol),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','package','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
