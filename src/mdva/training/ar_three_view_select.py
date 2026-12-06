"""Rank competing AR instance masks across three independently trained checkpoints."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import joblib
import numpy as np
from scipy.ndimage import find_objects,label
from sklearn.ensemble import HistGradientBoostingClassifier
from threadpoolctl import threadpool_limits

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate,matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import digest,exclusive,now,output_path


THRESHOLDS = (.30,.40,.50,.60,.70,.80,.90,.95)
ANCHOR_BONUSES = (0.,.08,.16,.24)
ARMS = ('concordant','all_ranked')


@dataclass
class Component:
    view: int
    identity: int
    box: tuple
    patch: np.ndarray
    area: int
    reference: int | None
    features: tuple
    support: int = 0
    score: float = 0.


def overlap(first,second,dy=0,dx=0):
    y0,y1,x0,x1 = first.box
    ay0,ay1,ax0,ax1 = second.box
    top,bottom = max(y0,ay0+dy),min(y1,ay1+dy)
    left,right = max(x0,ax0+dx),min(x1,ax1+dx)
    if top>=bottom or left>=right:
        return 0
    return int(np.count_nonzero(first.patch[top-y0:bottom-y0,left-x0:right-x0]
                 & second.patch[top-ay0-dy:bottom-ay0-dy,left-ax0-dx:right-ax0-dx]))


def conflicts(first,second):
    return any(overlap(first,second,dy,dx)>0 for dy,dx in ((0,0),(-1,0),(1,0),(0,-1),(0,1)))


def prepare(file,record):
    if digest(file)!=record['geometry_sha256']:
        raise ValueError('候选几何摘要变化')
    with np.load(file,allow_pickle=False) as archive:
        packed = archive['masks']
    if packed.shape!=(3,1024,128):
        raise ValueError('候选几何网格变化')
    masks = np.unpackbits(packed,axis=2).astype(bool)
    groups = []
    for view,(model,mask) in enumerate(zip(MODELS,masks,strict=True)):
        connected,count = label(mask)
        truth = {r['candidate']:r['reference'] for r in record['scores'][model]['matching_regions']}
        attrs = record['components'][model]
        if count!=len(attrs):
            raise ValueError('连通区域数量与归档不符')
        entries = []
        for i,bounds in enumerate(find_objects(connected),1):
            a = attrs[i-1]
            sy,sx = bounds
            patch = connected[bounds]==i
            if a['component']!=i or a['area']!=patch.sum():
                raise ValueError('候选编号或面积发生变化')
            width,height = sx.stop-sx.start,sy.stop-sy.start
            r = np.hypot((sy.start+sy.stop)/2-512,(sx.start+sx.stop)/2-512)/512
            features = (np.log1p(a['area']),a['area']/(width*height),abs(np.log(width/height)),r,
                        a['mean'],a['p90'],a['strong_fraction'],float(view==0))
            window = sy.start,sy.stop,sx.start,sx.stop
            entries.append(Component(view,i,window,patch,a['area'],truth.get(i),features))
        groups.append(entries)
    for view,group in enumerate(groups):
        for case in group:
            agreement = []
            for j,variants in enumerate(groups):
                if j!=view:
                    similarities = []
                    for other in variants:
                        pixels = overlap(case,other)
                        if pixels:
                            similarities.append((pixels/(case.area+other.area-pixels),pixels))
                    similarity,hits = max(similarities,default=(0.,0))
                    agreement.append((similarity,hits/case.area,len(similarities)))
            agreement.sort(reverse=True)
            case.support = sum(a[0]>=.35 for a in agreement)
            case.features += tuple(p for a in agreement for p in a)
    return [case for group in groups for case in group]


def fit(rows):
    matrix = np.asarray([c.features for row in rows for c in row])
    truth = [c.reference is not None for row in rows for c in row]
    if min(sum(truth),len(truth)-sum(truth))<100:
        raise ValueError('训练候选的已匹配与未匹配组数量不足')
    options = {'max_iter':70,'max_leaf_nodes':12,'learning_rate':.1,'l2_regularization':2.,
               'random_state':17,'early_stopping':False}
    return HistGradientBoostingClassifier(**options).fit(matrix,truth)


def rank(cases,model):
    if cases:
        scores = model.predict_proba(np.asarray([c.features for c in cases]))[:,1]
        for case,score in zip(cases,scores,strict=True):
            case.score = float(score)


def choice(cases,arm,threshold,anchor_bonus):
    available = [c for c in cases if c.score>=threshold and (arm!='concordant' or c.view==0 or c.support>0)]
    available.sort(key=lambda c:(-(c.score+(anchor_bonus if c.view==0 else 0)),c.view,c.identity))
    selected = []
    for case in available:
        if not any(conflicts(case,current) for current in selected):
            selected.append(case)
    return selected


def policy(hold,original):
    selections = {}
    for arm in ARMS:
        checked = []
        for threshold in THRESHOLDS:
            for bonus in ANCHOR_BONUSES:
                matched,unmatched = 0,0
                for group in hold:
                    chosen = choice(group,arm,threshold,bonus)
                    hits = len({c.reference for c in chosen if c.reference is not None})
                    matched += hits
                    unmatched += len(chosen)-hits
                checked.append({'threshold':threshold,'bonus':bonus,'matched':matched,'unmatched':unmatched})
        safe = [row for row in checked if row['matched']>=original['matched'] and row['unmatched']<=original['unmatched']]
        choices = safe or [row for row in checked if row['matched']>=original['matched']]
        opted = min(choices,key=lambda row:(row['unmatched']-row['matched'],row['unmatched'],-row['threshold'])) if choices else None
        selections[arm] = {'selected':opted,'held_supported_without_tradeoff':bool(safe),'held_grid':checked}
    return selections


def as_mask(cases):
    result = np.zeros((1024,1024),dtype=bool)
    for case in cases:
        y0,y1,x0,x1 = case.box
        result[y0:y1,x0:x1] |= case.patch
    return result


def run(dataset,corpus,output):
    output = output_path(output,dataset)
    summary,plan = (read(corpus/name) for name in ('summary.json','protocol.json'))
    if (summary['state']!='completed' or summary['test_accessed'] or summary['protocol_sha256']!=digest(corpus/'protocol.json')
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or any(digest(corpus/(name+'.json'))!=sha for name,sha in summary['rows_sha256'].items())):
        raise ValueError('三权重候选归档不完整或资料身份改变')
    split = {name:read(corpus/(name+'.json')) for name in ('fit','hold','development')}
    data = SegmentationDataset(dataset,'AR','validation')
    available = {r['uri']:r for r in data.rows}
    if set(available)!={r['uri'] for r in split['development']} or len(available)!=276:
        raise ValueError('仅允许冻结开发图')
    spec = {'code_sha256':digest(__file__),'corpus_sha256':digest(corpus/'summary.json'),
            'validation_split':'development only','thresholds':list(THRESHOLDS),'anchor_bonus':list(ANCHOR_BONUSES),
            'test_accessed':False,'deployed':False}
    frozen = output/'protocol.json'
    if frozen.exists() and read(frozen)!=spec:
        raise ValueError('候选排序协议变化')
    atomic_json(frozen,spec)
    def progress(state,**fields):
        atomic_json(output/'progress.json',{'state':state,'updated_utc':now(),**fields})
    with threadpool_limits(limits=4):
        progress('fitting')
        train = [prepare(corpus/'fit'/r['file'],r) for r in split['fit']]
        model = fit(train)
        hold = [prepare(corpus/'hold'/r['file'],r) for r in split['hold']]
        for group in hold:
            rank(group,model)
        hold_baseline = totals([r['scores'][MODELS[0]] for r in split['hold']])
        selected = policy(hold,hold_baseline)
        commit(output/'ranker.joblib',lambda stream:joblib.dump(model,stream))
        atomic_json(output/'fit.json',{'choices':selected,'hold_baseline':hold_baseline,
                    'weight_sha256':digest(output/'ranker.joblib'),'score_is_uncalibrated':True})
        rows = []
        for i,row in enumerate(split['development'],1):
            uri = row['uri']
            source = available[uri]
            base = row['scores'][MODELS[0]]
            base_ids = matched_ids(base)
            ref = np.load(data.source(source['mask_uri']),allow_pickle=False)
            candidates = prepare(corpus/'development'/row['file'],row)
            rank(candidates,model)
            evaluated = {}
            for arm in ARMS:
                params = selected[arm]['selected']
                chosen = choice(candidates,arm,params['threshold'],params['bonus']) if params else [c for c in candidates if c.view==0]
                mask = as_mask(chosen)
                score = pair_regions(mask,ref,'AR')
                if score['candidates']!=len(chosen):
                    raise ValueError('候选合并或重叠')
                new = matched_ids(score)
                evaluated[arm] = {'score':score,'gained':sorted(new-base_ids),'lost':sorted(base_ids-new),
                                  'source_counts':dict(Counter(MODELS[c.view] for c in chosen))}
            rows.append({'uri':uri,'date':row['date'],'arms':evaluated})
            if i%16==0 or i==len(available):
                progress('evaluating',evaluated=i,total=len(available))
    baseline = totals([r['scores'][MODELS[0]] for r in split['development']])
    results = {}
    for arm in ARMS:
        items = [r['arms'][arm] for r in rows]
        rating = totals([r['score'] for r in items])
        counts = Counter()
        for r in items:
            counts.update(r['source_counts'])
        results[arm] = {'score':rating,'gained':sum(len(r['gained']) for r in items),
                        'lost':sum(len(r['lost']) for r in items),'source_counts':dict(counts),
                        'passes_gate':gate(baseline,rating)}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','results':results,'baseline':baseline,'fit_sha256':digest(output/'fit.json'),
              'rows_sha256':digest(output/'rows.json'),'protocol_sha256':digest(frozen),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    progress('completed')
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
