"""Learn which disjoint AR pieces share an identity, preserving every foreground pixel."""
import argparse
from collections import Counter
from itertools import combinations
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import binary_erosion,find_objects
from scipy.optimize import linear_sum_assignment
from scipy.spatial import cKDTree
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
import torch

from .ar_fragment_candidate import native_candidates
from .ar_fragment_residuals import overlap_table
from .ar_grouped_cohorts import observation_groups
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import configure_environment,digest,exclusive,output_path


CUTS = (.50,.65,.75,.85,.95)


def pair_features(native,gray):
    """All decisions use the display and the candidate map alone."""
    pieces=[]
    neutral=np.median(gray[256:768:4,256:768:4])
    for i,box in enumerate(find_objects(native),1):
        cut=native[box]==i
        y,x=np.nonzero(cut)
        edge=np.column_stack(np.where(cut&~binary_erosion(cut)))+[box[0].start,box[1].start]
        pixels=gray[box][cut].astype(float)-neutral
        signed=pixels.sum()/max(1.,abs(pixels).sum())
        pieces.append((i,edge,cKDTree(edge),float(y.mean()+box[0].start),float(x.mean()+box[1].start),
                       len(y),signed,float(np.quantile(abs(pixels),.9))))
    edges=[]
    for a,b in combinations(pieces,2):
        dy,dx=abs(a[3]-b[3]),abs(a[4]-b[4])
        center=float(np.hypot(dx,dy))
        if center>200:
            continue
        gap=float(b[2].query(a[1],k=1)[0].min())
        if gap>96:
            continue
        small,large=sorted((a[5],b[5]))
        values=[np.log1p(gap),np.log1p(center),gap/np.sqrt(small),center/np.sqrt(large),
                dy/max(1.,center),np.log(large/small),np.log1p(small),np.log1p(large),
                a[6]*b[6],abs(a[6]-b[6]),min(a[7],b[7]),abs(a[7]-b[7])]
        edges.append({'ids':[a[0],b[0]],'features':list(map(float,values))})
    return edges


def identity_map(count,pairs):
    assignment=np.arange(count+1,dtype=np.uint16)
    used=set()
    for a,b in pairs:
        if not (0<a<b<=count) or used.intersection((a,b)):
            raise ValueError('只允许无共用端点的已登记成对候选')
        used.update((a,b))
        assignment[b]=a
    return np.unique(assignment,return_inverse=True)[1].astype(np.uint16)


def evaluate_groups(table,pairs):
    ids=np.asarray(table['reference_ids'],dtype=int)
    ref=np.asarray(table['reference_areas'],dtype=int)
    candidates=table['candidates']
    order=identity_map(len(candidates),pairs)[1:]-1
    n=len(candidates)-len(pairs)
    areas=np.zeros(n,dtype=int)
    hits=np.zeros((n,len(ids)),dtype=int)
    np.add.at(areas,order,[c['area'] for c in candidates])
    np.add.at(hits,order,np.asarray([c['hits'] for c in candidates],dtype=int).reshape(len(candidates),len(ids)))
    valid=(4*hits>=3*ref[None,:])&(2*hits>=areas[:,None])
    quality=2*hits/(areas[:,None]+ref[None,:])
    a,b=linear_sum_assignment(-valid.astype(float)*(1.+quality/(min(valid.shape)+1)))
    matched=[{'candidate':int(i+1),'reference':int(ids[j]),'reference_coverage':float(hits[i,j]/ref[j]),
              'candidate_coverage':float(hits[i,j]/areas[i])} for i,j in zip(a,b,strict=True) if valid[i,j]]
    return {'references':len(ref),'candidates':n,'matched':len(matched),'unmatched':n-len(matched),
            'unmatched_references':len(ref)-len(matched),'outside_all_reference':int(sum(hits.sum(axis=1)==0)),
            'empty_reference_images':int(not len(ref)),'matching_regions':matched}


def fit(samples,features):
    x,y=[],[]
    for item in samples:
        anchors=[]
        for c in item['table']['candidates']:
            # Unknown ownership and ties do not create artificial training negatives.
            owners=[i for i,h in enumerate(c['hits']) if h*2>c['area']]
            anchors.append(owners[0] if owners else None)
        for edge in item['edges']:
            a,b=(anchors[i-1] for i in edge['ids'])
            if a is not None and b is not None:
                x.append(edge['features'][:features])
                y.append(int(a==b))
    counts=Counter(y)
    if min(counts[0],counts[1])<10:
        raise ValueError(f'训练已有归属的碎片对不足 {dict(counts)}')
    scaler=StandardScaler().fit(x)
    model=LogisticRegression(C=.2,random_state=17,max_iter=1000).fit(scaler.transform(x),y)
    return {'counts':dict(counts),'mean':scaler.mean_.tolist(),'scale':scaler.scale_.tolist(),
            'weights':model.coef_[0].tolist(),'bias':float(model.intercept_[0])}


def decisions(edges,model,cut):
    weighted=[]
    for edge in edges:
        vector=edge['features'][:len(model['mean'])]
        logit=np.dot((np.asarray(vector)-model['mean'])/model['scale'],model['weights'])+model['bias']
        score=float(1/(1+np.exp(-np.clip(logit,-40,40))))
        if score>=cut:
            weighted.append((score,edge['ids']))
    used=set()
    pairs=[]
    for _,ids in sorted(weighted,key=lambda e:(-e[0],e[1])):
        if not used.intersection(ids):
            pairs.append(ids)
            used.update(ids)
    return pairs


def evaluate(rows,model,cut):
    results=[]
    for row in rows:
        pairs=decisions(row['edges'],model,cut)
        score=evaluate_groups(row['table'],pairs)
        old,new=matched_ids(row['table']['baseline']),matched_ids(score)
        results.append({'uri':row['uri'],'pairs':pairs,'score':score,'gained':sorted(new-old),'lost':sorted(old-new)})
    stats={'score':totals([r['score'] for r in results]),'joins':sum(len(r['pairs']) for r in results),
           'gained':sum(len(r['gained']) for r in results),'lost':sum(len(r['lost']) for r in results)}
    return stats,results


def run(dataset,candidate,package,training,transfer,output):
    configure_environment()
    cv2.setNumThreads(1)
    receipt,trial=read(candidate/'summary.json'),read(transfer/'summary.json')
    version,frozen=read(candidate/'candidate.json'),read(training/'protocol.json')
    hold_rows=read(transfer/'hold.json')
    expected={r['uri']:r['arms']['with_short_fallback']['score'] for r in hold_rows}
    if (any(r['test_accessed'] for r in (receipt,trial,version,frozen)) or version['source_sha256']!=digest(transfer/'summary.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json') or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors') or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or set(expected)!=set(frozen['hold_uris']) or len(expected)!=96):
        raise ValueError('不能更换已核验权重或留出图')
    fit_ids,hold_ids=set(frozen['training_uris']),set(expected)
    train=SegmentationDataset(dataset,'AR','train')
    if len(fit_ids)!=384 or any(group&fit_ids and group&hold_ids for group in (
            {r['uri'] for r in g} for g in observation_groups(train.rows))):
        raise ValueError('配对训练与阈值选择共享日期或 NOAA 组')
    protocol={'code_sha256':digest(__file__),'study':'same-instance logistic head, non-overlapping pairs',
              'source_sha256':receipt['version_sha256'],'cohort_sha256':digest(training/'protocol.json'),
              'thresholds':CUTS,'arms':['geometry','geometry_and_display'],'test_accessed':False,'deployed':False}
    path=output/'protocol.json'
    if path.exists() and read(path)!={**protocol,'thresholds':list(CUTS)}:
        raise ValueError('归组协议变化')
    atomic_json(path,protocol)
    protocol_sha=digest(path)
    by_uri={r['uri']:r for r in train.rows}
    base,card=load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('锚点权重改变')
    aux,_=load_model(package,device='cpu')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    subjects={}
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        for name,uris in (('fit',fit_ids),('hold',hold_ids)):
            samples=[]
            for i,uri in enumerate(sorted(uris),1):
                if (output/'PAUSE').exists():
                    raise InterruptedError('归组实验已暂停')
                dest=output/name/f'{i:03}.json'
                entry=read(dest)
                if entry is None:
                    with Image.open(train.source(uri)) as img:
                        native,_=native_candidates(img,base,aux,version['display_lut'],512,'cuda')
                        edges=pair_features(native,np.asarray(img.convert('L')))
                    ref=np.load(train.source(by_uri[uri]['mask_uri']),allow_pickle=False)
                    before=pair_regions(native>0,ref,'AR')
                    table=overlap_table(native,ref,before)
                    if before!=evaluate_groups(table,[]) or (name=='hold' and before!=expected[uri]):
                        raise ValueError('独立编号匹配与原单连通匹配不一致')
                    entry={'uri':uri,'table':table,'edges':edges,'protocol_sha256':protocol_sha}
                    atomic_json(dest,entry)
                if entry['uri']!=uri or entry['protocol_sha256']!=protocol_sha:
                    raise ValueError('配对特征缓存不符')
                samples.append(entry)
            subjects[name]=samples
    arms={}
    baseline=totals(list(expected.values()))
    for name,num in (('geometry',8),('geometry_and_display',12)):
        model=fit(subjects['fit'],num)
        held={str(cut):evaluate(subjects['hold'],model,cut)[0] for cut in CUTS}
        acceptable=[(s['score']['unmatched_references'],s['score']['unmatched'],-float(key),key)
                    for key,s in held.items() if s['joins'] and not s['lost'] and s['score']['unmatched']<=baseline['unmatched']]
        arms[name]={'model':model,'hold':held,'threshold':min(acceptable)[-1] if acceptable else None}
    atomic_json(output/'hold-selection.json',arms)
    selected={name:a for name,a in arms.items() if a['threshold'] is not None}
    if selected:
        dev=SegmentationDataset(dataset,'AR','validation')
        index={r['uri']:r for r in dev.rows}
        comparison={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'development.json')}
        items=[]
        for entry in read(candidate/'masks.json'):
            uri=entry['uri']
            src=candidate/entry['asset']
            if digest(src)!=entry['mask_sha256']:
                raise ValueError('开发候选编号图已变化')
            with Image.open(src) as img:
                native=np.array(img)
            with Image.open(dev.source(uri)) as img:
                edges=pair_features(native,np.asarray(img.convert('L')))
            ref=np.load(dev.source(index[uri]['mask_uri']),allow_pickle=False)
            table=overlap_table(native,ref,comparison[uri])
            if evaluate_groups(table,[])!=comparison[uri]:
                raise ValueError('开发基准无法复现')
            items.append({'uri':uri,'table':table,'edges':edges})
        for name,arm in selected.items():
            stats,rows=evaluate(items,arm['model'],float(arm['threshold']))
            arm['development']=stats
            arm['passes_gate']=not stats['lost'] and gate(trial['development']['arms']['with_short_fallback']['score'],stats['score'])
            atomic_json(output/(name+'-development.json'),rows)
    result={'state':'completed','arms':arms,'fit_images':len(fit_ids),'hold_images':len(expected),
            'hold_baseline':baseline,'development_baseline':trial['development']['arms']['with_short_fallback']['score'],
            'protocol_sha256':protocol_sha,'passed':[n for n,v in arms.items() if v.get('passes_gate')],
            'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','package','training','transfer','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
