"""Fit and compare AR candidate screening on the reserved training groups."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path

import cv2
import joblib
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, label
from scipy.optimize import linear_sum_assignment
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_hmi_registration import DISPLAY_RADIUS
from .ar_instance_guard import components
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_three_view_global import graph, optimum
from .ar_three_view_select import Component, as_mask, overlap
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_baseline
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


CUTS = (.20,.30,.40,.50,.60,.70,.80)
BONUSES = (0.,.10,.20)
REVIEW_WIDTH = .05
ARMS = ('protected','joint')


@dataclass
class Scene:
    candidates: list[Component]
    features: np.ndarray
    edges: list[int]
    overlaps: np.ndarray
    ref_sizes: np.ndarray
    reference_ids: np.ndarray
    primary: dict | None
    updated: dict | None
    uri: str
    date: str


def features(candidate, counterpart, gray, primary, newer):
    y0,y1,x0,x1 = candidate.box
    px = candidate.patch
    area = candidate.area
    height,width = px.shape
    radius = float(np.hypot((y0+y1-1)/2-511.5,(x0+x1-1)/2-511.5)/DISPLAY_RADIUS)
    stable = []
    for p in (primary,newer):
        v = p[y0:y1,x0:x1][px]
        stable.extend((float(v.mean()),float(np.quantile(v,.90)),float(np.mean(v>=.40)),
                       float(np.mean(v>=.70))))
    ny0,ny1,nx0,nx1 = max(0,y0-12),min(1024,y1+12),max(0,x0-12),min(1024,x1+12)
    inner = np.zeros((ny1-ny0,nx1-nx0),dtype=bool)
    inner[y0-ny0:y1-ny0,x0-nx0:x1-nx0] = px
    yy,xx = np.ogrid[ny0:ny1,nx0:nx1]
    disk = (yy-511.5)**2+(xx-511.5)**2 < (DISPLAY_RADIUS-5)**2
    image = gray[ny0:ny1,nx0:nx1].astype(np.float32)
    background = disk&binary_dilation(inner,iterations=10)&~binary_dilation(inner,iterations=3)
    mid = float(np.median(image[background])) if np.count_nonzero(background)>=16 else 127.5
    local = image[inner]-mid
    surround = float(np.quantile(np.abs(image[background]-mid),.95)) if background.any() else 0.
    pairs = [(overlap(candidate,m),m.area) for m in counterpart]
    common,other_area = max(pairs,default=(0,0))
    return (float(candidate.view==0),np.log1p(area),area/(height*width),abs(np.log(width/height)),radius,
            *stable,common/area,common/max(1,other_area),sum(n>0 for n,_ in pairs),
            float(np.quantile(np.abs(local),.95)),surround,float(np.mean(local>=18)),float(np.mean(local<=-18)),
            float(np.mean(disk[inner])))


def make_scene(uri,date,gray,primary,newer,kernel,reference=None):
    old,new = [components(regions(p,kernel)) for p in (primary,newer)]
    for p in old:
        p.view = 0
    cases = old+new
    values = np.asarray([features(c,new if c.view==0 else old,gray,primary,newer) for c in cases],dtype=float)
    if reference is None:
        identifiers = sizes = np.empty(0,dtype=int)
        hits = np.empty((len(cases),0),dtype=int)
        previous = updated = None
    else:
        identifiers,sizes = np.unique(reference,return_counts=True)
        positive = identifiers>0
        identifiers,sizes = identifiers[positive],sizes[positive]
        index = {n:k for k,n in enumerate(identifiers)}
        hits = np.zeros((len(cases),len(sizes)),dtype=int)
        for i,c in enumerate(cases):
            y0,y1,x0,x1 = c.box
            numbers,count = np.unique(reference[y0:y1,x0:x1][c.patch],return_counts=True)
            for n,overlap_area in zip(numbers,count,strict=True):
                if n>0:
                    hits[i,index[n]] = overlap_area
        previous,updated = (pair_regions(as_mask(group),reference,'AR') for group in (old,new))
    return Scene(cases,values,graph(cases),hits,sizes,identifiers,previous,updated,uri,date)


def metrics(scene,selected,detail=False):
    hits = scene.overlaps[selected]
    areas = np.array([scene.candidates[i].area for i in selected],dtype=int)
    recall = hits/scene.ref_sizes[None,:]
    precision = hits/areas[:,None]
    acceptable = (4*hits>=3*scene.ref_sizes[None,:])&(2*hits>=areas[:,None])
    measure = acceptable*(1+2*hits/(areas[:,None]+scene.ref_sizes[None,:])/(min(acceptable.shape)+1))
    lhs,rhs = linear_sum_assignment(-measure)
    pairs = [(i,j) for i,j in zip(lhs,rhs,strict=True) if acceptable[i,j]]
    result = {'matched':len(pairs),'unmatched':len(selected)-len(pairs)}
    if detail:
        result.update(references=len(scene.ref_sizes),candidates=len(selected),
                      unmatched_references=len(scene.ref_sizes)-len(pairs),
                      outside_all_reference=int(np.count_nonzero(hits.sum(axis=1)==0)),
                      empty_reference_images=int(not len(scene.ref_sizes)),
                      matching_regions=[{'candidate':int(i+1),'reference':int(scene.reference_ids[j]),
                                         'reference_coverage':float(recall[i,j]),'candidate_coverage':float(precision[i,j])}
                                        for i,j in pairs])
    return result


def positive_labels(scene):
    areas = np.array([p.area for p in scene.candidates],dtype=int)
    hits = scene.overlaps
    eligible = (4*hits>=3*scene.ref_sizes[None,:])&(2*hits>=areas[:,None])
    return eligible.any(axis=1)


def fit(scenes):
    points = np.concatenate([s.features for s in scenes if s.candidates])
    labels = np.concatenate([positive_labels(s) for s in scenes if s.candidates])
    if not np.isfinite(points).all() or min(np.count_nonzero(labels),np.count_nonzero(~labels))<20:
        raise ValueError('独立训练候选正负对照不足或有非有限变量')
    models = {'logistic':make_pipeline(StandardScaler(),LogisticRegression(C=.15,max_iter=1000,random_state=17)),
              'shallow_tree':HistGradientBoostingClassifier(max_iter=40,max_leaf_nodes=5,
                        l2_regularization=8.,min_samples_leaf=16,early_stopping=False,random_state=17)}
    for predictor in models.values():
        predictor.fit(points,labels)
    return models,{'features':points.shape[1],'samples':len(points),'matching':int(labels.sum()),
                   'unmatched':len(points)-int(labels.sum())}


def apply(scene,scores,arm,cutoff,bonus):
    old = {i for i,c in enumerate(scene.candidates) if c.view==0}
    options = []
    if arm=='joint':
        weights = [round(100000*(score-cutoff+(bonus if i in old else 0.)))
                   if score>=cutoff else 0 for i,score in enumerate(scores)]
        options = optimum(scene.edges,weights)
    else:
        options = sorted(old)
        used = set()
        for i in sorted(set(range(len(scores)))-old,key=lambda i:(-scores[i],i)):
            if scores[i]<cutoff:
                continue
            touching = [j for j in old if (scene.edges[i]>>j)&1]
            if len(touching)>1:
                continue
            anchor = touching[0] if touching else None
            if anchor is not None:
                before,after = scene.candidates[anchor],scene.candidates[i]
                if (anchor in used or scores[i]<scores[anchor]+bonus
                        or overlap(before,after)<.65*before.area
                        or not .65*before.area<=after.area<=2.75*before.area):
                    continue
            if any((scene.edges[i]>>j)&1 for j in options if j!=anchor):
                continue
            if anchor is not None:
                options.remove(anchor)
                used.add(anchor)
            options.append(i)
    # A near-threshold isolated classification is retained as a review item.
    # A shape that overlaps a displayed candidate is the same review location.
    pending = [i for i in sorted(set(range(len(scores)))-set(options),key=lambda i:(-scores[i],i))
               if cutoff-REVIEW_WIDTH<=scores[i]<cutoff and not any((scene.edges[i]>>j)&1 for j in options)]
    review = []
    for i in pending:
        if not any((scene.edges[i]>>j)&1 for j in review):
            review.append(i)
    return sorted(options),review


def ranking(model,scene):
    return model.predict_proba(scene.features)[:,1] if scene.candidates else np.zeros(0)


def check_hold(scenes,models):
    baseline = totals([s.primary for s in scenes])
    trials = []
    for name,model in models.items():
        scores = [ranking(model,s) for s in scenes]
        for arm in ARMS:
            for cutoff in CUTS:
                for bonus in BONUSES:
                    hits = extras = pending = 0
                    for scene,p in zip(scenes,scores,strict=True):
                        selected,review = apply(scene,p,arm,cutoff,bonus)
                        score = metrics(scene,selected)
                        hits += score['matched']
                        extras += score['unmatched']
                        pending += len(review)
                    trials.append({'model':name,'arm':arm,'cutoff':cutoff,'bonus':bonus,
                                   'matched':hits,'unmatched':extras,'review':pending})
    good = [r for r in trials if r['matched']>=baseline['matched']
            and r['unmatched']+r['review']<=baseline['unmatched']]
    key = lambda r:(r['matched'], -r['unmatched']-r['review'], r['cutoff'])
    return {'baseline':baseline,'accepted':max(good,key=key) if good else None,
            'best_matching_diagnostic':max(trials,key=key),'trials':trials}


@torch.inference_mode()
def run(dataset,experiment,training,split,corpus,archive,package,guard,output):
    configure_environment()
    cv2.setNumThreads(1)
    fold = read(split)
    report = read(training/'summary.json')
    trial = read(training/'protocol.json')
    original = read(corpus/'summary.json')
    origin = read(archive/'s42/protocol.json')
    historic = read(archive/'quiet/summary.json')
    fixed = read(guard/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (fold,report,trial,original,origin,historic,fixed))
            or any(r['state']!='completed' for r in (report,original,historic,fixed))
            or any(r['manifest_sha256']!=manifest for r in (fold,trial,origin))
            or fold['training_protocol_sha256']!=digest(training/'protocol.json')
            or report['protocol_sha256']!=fold['training_protocol_sha256']
            or original['protocol_sha256']!=digest(corpus/'protocol.json')
            or any(digest(corpus/(part+'.json'))!=original['rows_sha256'][part] for part in ('hold','development'))
            or digest(archive/'quiet/rows.json')!=historic['rows_sha256']):
        raise ValueError('筛选须使用隔离的已冻结训练或开发资料')
    if (len(fold['fit_uris'])!=72 or len(fold['hold_uris'])!=96
            or set(fold['fit_uris'])&(set(trial['training_uris'])|set(trial['hold_uris']))):
        raise ValueError('候选过滤的训练及留出范围重叠')
    torch.cuda.set_per_process_memory_fraction(.73)
    checkpoint = training/'instance_coverage/last.pt'
    if (digest(checkpoint)!=report['results']['instance_coverage']['development']['checkpoint_sha256']
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=origin['checkpoint_sha256']):
        raise ValueError('仅使用已完成的两套权重')
    legacy,config,saved = load_baseline(experiment,MODELS[0],dataset)
    del saved
    net,card = load_model(package,device='cpu')
    latest = load_checkpoint(checkpoint)
    if (latest['identity']!=read(checkpoint.parent/'identity.json')
            or latest['epoch']!=trial['epochs'] or card['weights_sha256']!=trial['weights_sha256']):
        raise ValueError('逐活动区检查点身份变化')
    net.load_state_dict(latest['model'])
    del latest
    net.cuda().eval()
    schedule = {'code_sha256':digest(__file__),'dataset_sha256':manifest,'split_sha256':digest(split),
                'prior_sha256':digest(training/'summary.json'),'source_sha256':digest(corpus/'summary.json'),
                'guard_sha256':digest(guard/'summary.json'),'cuts':list(CUTS),'bonuses':list(BONUSES),
                'arms':list(ARMS),'quiet_sha256':digest(archive/'quiet/summary.json'),'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=schedule:
        raise ValueError('候选筛选协议变化')
    atomic_json(path,schedule)
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    resources = Resources()

    def emit(stage,i,total):
        atomic_json(output/'progress.json',{'state':'running','pid':os.getpid(),'stage':stage,'processed':i,
                                           'total':total,'resource':resources.sample(),'updated_utc':now()})

    def scene(data,item,target):
        with Image.open(data.source(item['uri'])) as source:
            gray = source.convert('L')
        remap = gray.point(lut)
        baseline = predict(legacy,remap,config['config']['size'],'cuda')
        proposed = predict(net,remap,card['config']['size'],'cuda')
        return make_scene(item['uri'],item['date'],np.asarray(gray),baseline,proposed,kernel,target)

    def cohort(part,data,uris):
        index = {r['uri']:r for r in data.rows}
        baseline = {r['uri']:r['scores'][MODELS[0]] for r in read(corpus/(part+'.json'))} if part!='fit' else {}
        second = {}
        if part!='fit':
            work = training/'instance_coverage'
            work = work if part=='development' else work/part
            rows = work/'development-rows.json'
            if digest(rows)!=report['results']['instance_coverage'][part]['rows_sha256']:
                raise ValueError('旧逐图结果身份变化')
            second = {r['uri']:r['score'] for r in read(rows)}
            if set(uris)!=baseline.keys() or set(uris)!=second.keys():
                raise ValueError('不允许使用不同评估样本')
        for i,uri in enumerate(uris,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已安全暂停复算')
            item = index[uri]
            target = np.load(data.source(item['mask_uri']),allow_pickle=False)
            report_unit = scene(data,item,target)
            if part!='fit' and (report_unit.primary!=baseline[uri] or report_unit.updated!=second[uri]):
                raise ValueError('两套旧候选必须原样复现')
            if i%12==0 or i==len(uris):
                emit(part,i,len(uris))
            yield report_unit,target

    with threadpool_limits(limits=4):
        train = SegmentationDataset(dataset,'AR','train')
        estimators,count = fit([x for x,_ in cohort('fit',train,fold['fit_uris'])])
        commit(output/'rankers.joblib',lambda stream:joblib.dump(estimators,stream))
        held = [x for x,_ in cohort('hold',train,fold['hold_uris'])]
        decision = check_hold(held,estimators)
        atomic_json(output/'fit.json',{'fit':count,**decision})
        rule = decision['accepted'] or decision['best_matching_diagnostic']
        validation = SegmentationDataset(dataset,'AR','validation')
        rows = []
        for sample,target in cohort('development',validation,[r['uri'] for r in validation.rows]):
            p = ranking(estimators[rule['model']],sample)
            candidate,review = apply(sample,p,rule['arm'],rule['cutoff'],rule['bonus'])
            score = pair_regions(as_mask([sample.candidates[i] for i in candidate]),target,'AR')
            direct = metrics(sample,candidate)
            if score['candidates']!=len(candidate) or any(score[k]!=direct[k] for k in direct):
                raise ValueError('快速候选评分必须与原图逐像素匹配一致')
            found,old = matched_ids(score),matched_ids(sample.primary)
            rows.append({'uri':sample.uri,'date':sample.date,'baseline':sample.primary,'score':score,
                         'gained':sorted(found-old),'lost':sorted(old-found),
                         'review':len(review),'selected':[
                             {'view':sample.candidates[i].view,'bounds':list(sample.candidates[i].box),
                              'score':float(p[i])} for i in candidate]})
        quiet = []
        for item in read(archive/'quiet/rows.json'):
            if digest(validation.source(item['uri']))!=item['image_sha256']:
                raise ValueError('历史宁静筛查图片变化')
            candidate = scene(validation,item,None)
            scores = ranking(estimators[rule['model']],candidate)
            selected,pending = apply(candidate,scores,rule['arm'],rule['cutoff'],rule['bonus'])
            quiet.append({'date':item['date'],'candidates':len(selected),'review':len(pending)})
    if len(quiet)!=historic['images'] or len(rows)!=276:
        raise ValueError('开发和历史筛查未完整复算')
    base = totals([r['baseline'] for r in rows])
    value = totals([r['score'] for r in rows])
    reference = fixed['reports']['development']['arms']['replace_and_supported']['score']
    pending = sum(r['review'] for r in rows)
    quiet_auto = sum(r['candidates']>0 for r in quiet)
    quiet_total = sum(r['candidates']+r['review']>0 for r in quiet)
    allowed = bool(decision['accepted'] and gate(base,value) and gate(reference,value)
                   and value['unmatched']+pending<=reference['unmatched']
                   and quiet_total<=historic['enhanced_images_with_candidates'])
    atomic_json(output/'development.json',rows)
    atomic_json(output/'quiet.json',quiet)
    result = {'state':'completed','fit':count,'selected_rule':rule,'hold_qualified':bool(decision['accepted']),
              'development':value,'baseline':base,'protected_reference':reference,
              'gained':sum(len(r['gained']) for r in rows),'lost':sum(len(r['lost']) for r in rows),
              'review':pending,'quiet_screen_images':len(quiet),'quiet_auto':quiet_auto,
              'quiet_with_review':quiet_total,'quiet_is_verified_negative':False,
              'gate_original':gate(base,value),'gate_protected':gate(reference,value),'passes_gate':allowed,
              'rankers_sha256':digest(output/'rankers.joblib'),'rows_sha256':digest(output/'development.json'),
              'resource':resources.sample(),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','training','split','corpus','archive','package','guard','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            print(run(**vars(args)),flush=True)
            atomic_json(args.output/'progress.json',{'state':'completed','updated_utc':now()})
        except InterruptedError as error:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(error),'updated_utc':now()})
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
