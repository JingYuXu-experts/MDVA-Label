"""Reproduce the January 29 evidence and compare protected contour growth."""
from pathlib import Path
from datetime import datetime, timedelta
from collections import Counter, defaultdict
from io import BytesIO
import base64
import json
import random
import cv2
import numpy as np
import torch
from PIL import Image
from scipy import ndimage as nd
from safetensors.torch import load_file
from .ar_fragment_candidate import native_candidates, regions, components, protect, RADIUS, predict
from .ar_hourly_review import measure, checked_frame, snapshot, plot
from .ar_candidate_field_evidence import training_pool
from .ar_training_coverage import validate_field
from .ar_continuum_geometry import inspect_pair, read_native
from .ar_island_identity import identity_map, evaluate_groups
from .ar_fragment_residuals import overlap_table
from .ar_seeded_extent import seeded_growth
from .ar_protected_merge import matched_ids, gate
from .recognition_approximate_audit import totals
from .inference import load_model
from .datasets import SegmentationDataset
from .runtime import exclusive, configure_environment, digest, Resources
from .durable import atomic_json, commit
from .journal import read

R = Path('out/recognition-improvement-20261118')
O = R/'ar-physical-growth-20261203-v2'
C = R/'ar-fragment-candidate-01'
N = R/'ar-sharp-neighbor-joins-01'
D = Path('out/pretraining-20261112/dataset-ready')
P = Path('out/training-20261112-v2/packages/AR-A0-s42')
K = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(17,17))
TARGET = '20210130_000000'
def index(rows):
    return {row['uri']:row for row in rows}

def picture(image):
    stream=BytesIO()
    image.save(stream,format='PNG')
    return 'data:image/png;base64,'+base64.b64encode(stream.getvalue()).decode()

def overlay(gray, layers):
    img=np.array(gray.convert('RGB'))
    for mask,color in layers:
        img[mask & ~nd.binary_erosion(mask)]=color
    return Image.fromarray(img)

def focus(data, item, native, current, older, ref):
    uri=item['uri']
    old=next(r for r in older if r.area==466 and list(r.box)==[309,332,624,657])
    oldmask=np.zeros_like(ref,bool)
    a,b,c,d=old.box
    oldmask[a:b,c:d]=old.patch
    masks=[oldmask,native==1,native==2]
    assert masks[1].sum()==815 and not ref[masks[1]].any()
    stamp=datetime.strptime(TARGET,'%Y%m%d_%H%M%S')
    _,head,_,obs=checked_frame(current['folder']/current['source']['filename'],current['source'],stamp)
    field=validate_field(current)
    ctx=head,current['registration'],field,obs
    frames={}; sources={}
    for h in [-1,1]:
        when=stamp+timedelta(hours=h)
        try:
            path,source=snapshot({'uri':f'hmi.m_720s.{when:%Y%m%d_%H%M%S}_TAI.3.magnetogram.jpg'},O/'sources'/str(h))
            frames[h]=checked_frame(path,source,when)
            sources[h]={'sha256':source['sha256'],'observed':frames[h][3].isoformat()}
        except (OSError,ValueError,KeyError) as e:
            frames[h]=None; sources[h]={'error':str(e)}
    gray=Image.open(data.source(uri)).convert('L')
    cont=next(Path('datas of importance/Standardized Solar Observation Image Dataset').rglob('hmi.ic_720s.20210130_000000_TAI.3.continuum.jpg'))
    geom=inspect_pair(read_native(data.source(uri)),read_native(cont))
    figures=[]; rows=[]
    yy,xx=np.indices(field.shape); rad=np.hypot(yy-511.5,xx-511.5)
    for tag,mask in zip(['旧候选','当前参考外候选','当前矩形参考匹配候选'],masks):
        y,x=np.where(mask);box=(max(0,x.min()-18),max(0,y.min()-18),min(1024,x.max()+19),min(1024,y.max()+19))
        local=(abs(rad-np.median(rad[mask]))<12)&(np.hypot(yy-y.mean(),xx-x.mean())<100)&(native==0)&np.isfinite(field)
        values=np.abs(field[mask]);metrics={str(h):measure(ctx,f,mask) if f else {} for h,f in frames.items()}
        rows.append(dict(name=tag,area=int(mask.sum()),bbox=[int(v) for v in (y.min(),y.max()+1,x.min(),x.max()+1)],reference_pixels=int((mask&(ref>0)).sum()),p95_G=float(np.percentile(values,95)),background_p95_G=float(np.percentile(abs(field[local]),95)),unsigned_sum_G_pixel=float(values.sum()),hours=metrics))
        figures.append(picture(overlay(gray,[(ref>0,[0,255,100]),(mask,[255,156,20])]).crop(box).resize((240,200))))
    plot(gray,ctx,frames,masks[:2],O/'hourly.png')
    bulletin=next(r for r in read(R/'ar-candidate-review-srs-01/rows.json') if r['uri']==uri and r['area']==466)
    result=dict(uri=uri,utc=obs.isoformat(),source=current['source'],hours=sources,rows=rows,intersection=int((masks[0]&masks[1]).sum()),continuum_geometry=geom,continuum_sha256=digest(cont),srs_466=bulletin['noaa'],status='待复核',figures=figures)
    atomic_json(O/'case.json',result)

def growth(base,prob,field,threshold,distance):
    # Work on local windows. Roll back both owners if territories touch.
    out=base.copy(); owner=np.zeros_like(base); conflicts=set()
    for i,box in enumerate(nd.find_objects(base),1):
        y,x=box
        sl=np.s_[max(0,y.start-distance-1):y.stop+distance+1,max(0,x.start-distance-1):x.stop+distance+1]
        local=base[sl]; core=local==i
        near=nd.distance_transform_edt(~core)<=distance
        if field is None:
            proposal=seeded_growth(core,near&(prob[sl]>=.4)) & ~core
        else:
            f=field[sl]; proposal=np.zeros_like(core)
            for sign in (-1,1):
                seed=core & (sign*f>=2*threshold)
                lbl,n=nd.label(seed); sizes=np.bincount(lbl.ravel())
                seed &= sizes[lbl]>=2
                proposal |= nd.binary_propagation(seed,mask=near&(sign*f>=threshold))
            proposal &= ~core
        neighborhood=nd.binary_dilation(proposal)
        touching=set(np.unique(local[neighborhood]))|set(np.unique(owner[sl][neighborhood]))
        touching-={0,i}
        if touching: conflicts.update({i,*touching})
        owner[sl][proposal]=i
    add=(owner>0)&(base==0)&~np.isin(owner,list(conflicts))
    out[add]=owner[add]
    return out,sorted(map(int,conflicts))

def run():
    configure_environment();cv2.setNumThreads(1)
    manifest=digest(D/'manifest-hashes.json')
    pools,_=training_pool(Path('out/solar-observation-audit-20261118'),manifest)
    version=read(C/'candidate.json');masks=index(read(C/'masks.json'))
    assert digest(C/'auxiliary.safetensors')==version['auxiliary_sha256'] and manifest==version['data_sha256']
    model,card=load_model(P,device='cpu');aux,_=load_model(P,device='cpu')
    assert card['weights_sha256']==version['anchor_sha256']
    aux.load_state_dict(load_file(str(C/'auxiliary.safetensors'),device='cpu'))
    torch.cuda.set_per_process_memory_fraction(.73);model.cuda().eval();aux.cuda().eval()
    held=read(N/'hold.json'); fit=set(pools['train'])-{r['uri'] for r in held}
    noise=[]
    for uri in sorted(fit):
        f=validate_field(pools['train'][uri])[300:724:8,300:724:8];noise.append(float(np.nanmedian(abs(f))))
    threshold=max(1.,float(np.median(noise))*4)
    protocol=dict(code=digest(__file__),manifest=manifest,baseline=digest(N/'summary.json'),noise_training_images=len(noise),threshold_G=threshold,distances=[4,8],control_probability=.4)
    if (O/'protocol.json').exists() and read(O/'protocol.json')!=protocol:raise ValueError('冻结配置变化')
    atomic_json(O/'protocol.json',protocol)
    dist=4
    for part,split in [('hold','train'),('development','validation')]:
        rows=read(N/(part+'.json'));data=SegmentationDataset(D,'AR',split);registry=index(data.rows)
        guard=index(read(R/('ar-sharp-guard-'+part+'-01')/'rows.json'))
        summaries=[];resources=Resources()
        for j,row in enumerate(rows):
            uri=row['uri']; saved=O/part/f'{j:03}.json'
            if saved.exists():
                record=read(saved);assert record['uri']==uri;summaries.append(record);continue
            if (O/'PAUSE').exists():raise InterruptedError()
            item=registry[uri];gray=Image.open(data.source(uri)).convert('L');view=gray.point(version['display_lut']);size=card['config']['size']
            prob=predict(model,view,size,'cuda');reg=pools[split].get(uri)
            field=validate_field(reg) if reg else None
            if part=='hold':
                native=native_candidates(gray,model,aux,version['display_lut'],size,'cuda')[0]
                pairs=[guard[uri]['ids']] if guard.get(uri,{}).get('accepted') else []
            else:
                entry=masks[uri];path=C/entry['asset'];assert digest(path)==entry['mask_sha256']
                native=np.array(Image.open(path));pairs=guard[uri]['accepted']
            base=identity_map(int(native.max()),pairs+row['added'])[native];ref=np.load(data.source(item['mask_uri']))
            if TARGET in uri and part=='development':
                q=predict(aux,view,size,'cuda')
                old=components(__import__('mdva.training.ar_three_view_select',fromlist=['as_mask']).as_mask(protect(components(regions(prob,K)),components(regions(q,K)),prob,extra=True)[0]))
                focus(data,item,native,reg,old,ref)
            arms={'baseline':(base,[]),'seeded':growth(base,prob,None,0,8)}
            for radius in ([4,8] if part=='hold' else [dist]):
                arms[f'physical{radius}']=growth(base,prob,field,threshold,radius) if reg else (base,[])
            scores={}
            for name,(mask,conflicts) in arms.items():
                score=evaluate_groups(overlap_table(mask,ref,None),[])
                before=matched_ids(row['score']);after=matched_ids(score)
                scores[name]=dict(score=score,gained=sorted(after-before),lost=sorted(before-after),conflicts=conflicts,added=int(np.sum((mask>0)&(base==0))))
                if name.startswith('physical') and part=='development' and (after!=before or conflicts or j==0):
                    img=overlay(gray,[(ref>0,[20,255,120]),(base>0,[95,155,255]),((mask>0)&(base==0),[255,150,0])]);dest=O/'cases'/f'{j}.png';dest.parent.mkdir(exist_ok=True);img.save(dest)
            assert scores['baseline']['score']==row['score']
            rectangular=[int(v) for v in np.unique(ref[ref>0]) if (lambda y,x:len(y)==(np.ptp(y)+1)*(np.ptp(x)+1))(*np.where(ref==v))]
            record=dict(uri=uri,arms=scores,registered=reg is not None,rectangular=rectangular);atomic_json(saved,record);summaries.append(record)
            if j%12==0:atomic_json(O/'progress.json',dict(part=part,images=j+1,resource=resources.sample()))
        scores={n:totals([v['arms'][n]['score'] for v in summaries]) for n in summaries[0]['arms']}
        atomic_json(O/(part+'.json'),summaries)
        if part=='hold':
            dist=min((4,8),key=lambda d:(-scores[f'physical{d}']['matched'],sum(len(v['arms'][f'physical{d}']['lost']) for v in summaries),d))
        atomic_json(O/(part+'-scores.json'),dict(scores=scores,distance=dist,registered=sum(v['registered'] for v in summaries)))
    atomic_json(O/'progress.json',dict(state='completed'))

if __name__=='__main__':
    O.mkdir(parents=True,exist_ok=True)
    with exclusive(Path('.mdva/training-gpu.lock')),torch.inference_mode():run()

