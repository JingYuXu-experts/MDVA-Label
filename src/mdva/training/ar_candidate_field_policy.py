"""Evaluate whether calibrated HMI magnetic evidence reduces protected candidate review."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import joblib
import numpy as np
from scipy.optimize import linear_sum_assignment
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .ar_protected_merge import gate, matched_ids
from .durable import atomic_json, commit
from .forecast_srs_availability import utc
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest, exclusive, now, output_path


THRESHOLDS = (.05,.10,.15,.20,.25,.30,.35,.40,.45,.50)
MODELS = ('display','display_and_field')
RESAMPLES = 2000


def geometry(row):
    count,refs = len(row['candidates']),len(row['reference_ids'])
    areas = np.asarray([c['area'] for c in row['candidates']],dtype=int)
    hits = np.asarray([c['hits'] for c in row['candidates']],dtype=int).reshape(count,refs)
    reference_areas = np.asarray(row['reference_areas'],dtype=int)
    valid = (4*hits>=3*reference_areas[None,:]) & (2*hits>=areas[:,None])
    quality = 2*hits/(areas[:,None]+reference_areas[None,:])
    return hits, valid, quality


def matches(row, selected, shapes):
    hits,valid,quality = shapes
    candidate = valid[selected]
    metric = candidate*(1+quality[selected]/(min(candidate.shape)+1))
    lhs,rhs = linear_sum_assignment(-metric)
    ids = {row['reference_ids'][j] for i,j in zip(lhs,rhs,strict=True) if candidate[i,j]}
    return ids,int(np.count_nonzero(hits[selected].sum(axis=1)==0))


def model_features(candidates, model):
    return np.asarray([row['display'] + (row['physical'] if model==MODELS[1] else []) for row in candidates],dtype=float)


def measured(rows):
    out = []
    for row in rows:
        valid = geometry(row)[1].any(axis=1)
        for i,candidate in enumerate(row['candidates']):
            if candidate['state']=='measured':
                out.append((row['date'],candidate,int(valid[i])))
    return out


def train(rows):
    samples = measured(rows)
    labels = np.asarray([truth for _,_,truth in samples])
    if min(int(labels.sum()),int(len(labels)-labels.sum()))<30:
        raise ValueError('配准候选的标注匹配对照不足')
    models = {}
    for name in MODELS:
        features = model_features([c for _,c,_ in samples],name)
        if not np.isfinite(features).all():
            raise ValueError('候选含非有限特征')
        model = make_pipeline(StandardScaler(),LogisticRegression(C=.15,random_state=17,max_iter=1000))
        model.fit(features,labels)
        models[name] = model
    return models,{'samples':len(labels),'geometrically_eligible':int(labels.sum()),'ineligible_against_reference':int(len(labels)-labels.sum())}


def ranking(row, model, name):
    indices = np.array([i for i,c in enumerate(row['candidates']) if c['state']=='measured'],dtype=int)
    values = np.ones(len(row['candidates']),dtype=float)
    if len(indices):
        values[indices] = model.predict_proba(model_features([row['candidates'][i] for i in indices],name))[:,1]
    return values


def assess(row, scores, cutoff):
    shapes = geometry(row)
    previous = row['baseline']
    baseline_ids = matched_ids(previous)
    factual_ids,factual_extra = matches(row,np.arange(len(scores)),shapes)
    if factual_ids!=baseline_ids or factual_extra!=previous['outside_all_reference']:
        raise ValueError('候选级匹配必须复现像素级基准')
    definite = np.asarray([c['outside_verified_disk'] for c in row['candidates']],dtype=bool)
    if np.any(definite & shapes[1].any(axis=1)):
        raise ValueError('日面外判定与可匹配参考冲突，不能自动处置')
    review = (scores<cutoff)&~definite
    kept = np.flatnonzero(~(definite|review))
    selected,extra = matches(row,kept,shapes)
    u = len(kept)-len(selected)
    n = previous['references']
    result = {'references':n,'matched':len(selected),'candidates':len(kept),'unmatched':u,
              'outside_all_reference':extra,'unmatched_references':n-len(selected),
              'empty_reference_images':int(n==0)}
    review_matched = int(np.count_nonzero(review & shapes[1].any(axis=1)))
    return {'score':result,'lost':sorted(baseline_ids-selected),'gained':sorted(selected-baseline_ids),
            'review':np.flatnonzero(review).tolist(),'confirmed_background':np.flatnonzero(definite).tolist(),
            'review_geometrically_eligible':review_matched,'remaining_work':u+int(np.count_nonzero(review))}


def summarize(rows):
    s = totals([r['score'] for r in rows])
    return {'score':s,**{k:sum(len(r[k]) for r in rows) for k in ('lost','gained','review','confirmed_background')},
            **{k:sum(r[k] for r in rows) for k in ('review_geometrically_eligible','remaining_work')}}


def select(rows, model, name):
    controls = totals([r['baseline'] for r in rows])
    decisions = []
    scores = [ranking(row,model,name) for row in rows]
    for cut in THRESHOLDS:
        value = summarize([assess(row,p,cut) for row,p in zip(rows,scores,strict=True)])
        decisions.append({'cutoff':cut,**value})
    viable = [row for row in decisions if (row['lost']==0 and row['remaining_work']<=controls['unmatched']
                                          and row['score']['matched']>=controls['matched'])]
    key = lambda row:(row['score']['unmatched'], -row['cutoff'])
    policy = min(viable,key=key) if viable else None
    return {'policy':policy,'candidates':decisions,
            'baseline':controls}


def discrimination(rows, models):
    common = measured(rows)
    labels = np.asarray([v for _,_,v in common],dtype=int)
    if len(set(labels))<2:
        raise ValueError('共同评价候选没有两类标注结果')
    values = {name:model.predict_proba(model_features([c for _,c,_ in common],name))[:,1]
              for name,model in models.items()}
    days = [int(utc(day+'T00:00:00+00:00').timestamp()//(27*86400)) for day,_,_ in common]
    blocks = [np.flatnonzero(np.asarray(days)==d) for d in sorted(set(days))]
    point = {name:float(average_precision_score(labels,p)) for name,p in values.items()}
    samples = []
    if len(blocks)>=4:
        rng = np.random.default_rng(2026)
        for positions in rng.integers(0,len(blocks),size=(RESAMPLES,len(blocks))):
            draw = np.concatenate([blocks[i] for i in positions])
            truth = labels[draw]
            if len(set(truth))==2:
                samples.append(float(average_precision_score(truth,values[MODELS[1]][draw])
                                     -average_precision_score(truth,values[MODELS[0]][draw])))
    return {'candidates':len(common),'geometrically_eligible':int(labels.sum()),'point_ap':point,
            'paired_ci_95':np.quantile(samples,[.025,.975]).tolist() if samples else None,
            'resamples_used':len(samples),'date_blocks':len(blocks)}


def run(dataset,evidence,guard,output):
    source,strong = (read(p/'summary.json') for p in (evidence,guard))
    spec = read(evidence/'protocol.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (source,strong))
            or spec['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or source['protocol_sha256']!=digest(evidence/'protocol.json')
            or spec['guard_sha256']!=digest(guard/'summary.json')
            or any(source['parts'][part]['rows_sha256']!=digest(evidence/(part+'.json'))
                   for part in ('fit','hold','development','quiet'))):
        raise ValueError('只能比较已登记的候选、开发结果和历史筛查')
    protocol = {'code_sha256':digest(__file__),'evidence_sha256':digest(evidence/'summary.json'),
                'thresholds':list(THRESHOLDS),'policy':'no loss on hold; no missing-field suppression, no unverified exclusion',
                'resamples':RESAMPLES,'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('模型比较规则已冻结')
    atomic_json(plan,protocol)
    fit,hold = (read(evidence/(p+'.json')) for p in ('fit','hold'))
    if {r['uri'] for r in fit}&{r['uri'] for r in hold} or {r['date'] for r in fit}&{r['date'] for r in hold}:
        raise ValueError('训练和留出观测重叠')
    with threadpool_limits(limits=4):
        models,fit_summary = train(fit)
        commit(output/'models.joblib',lambda stream:joblib.dump(models,stream))
        chosen = {name:select(hold,model,name) for name,model in models.items()}
        atomic_json(output/'hold-selection.json',chosen)
        dev,quiet = (read(evidence/(p+'.json')) for p in ('development','quiet'))
        baseline = totals([r['baseline'] for r in dev])
        if baseline!=strong['reports']['development']['arms']['replace_and_supported']['score']:
            raise ValueError('最强保护对照在同样开发图必须一致')
        statistics = {name:discrimination(rows,models) for name,rows in (('hold',hold),('development',dev))}
        outcomes = {}
        screen = strong['quiet_with_candidates']['replace_and_supported']
        records = [{'uri':row['uri'],'date':row['date'],'baseline':row['baseline'],
                    'candidate_evidence':dict(Counter(c['state'] for c in row['candidates'])),'models':{}}
                   for row in dev]
        for name,model in models.items():
            setting = chosen[name]['policy']
            cut = setting['cutoff'] if setting else 0.
            decisions = [assess(row,ranking(row,model,name),cut) for row in dev]
            for target,decision in zip(records,decisions,strict=True):
                target['models'][name] = decision
            result = summarize(decisions)
            history = [assess(row,ranking(row,model,name),cut) for row in quiet]
            history_count = sum(row['score']['candidates']+len(row['review'])>0 for row in history)
            exact = gate(baseline,result['score'])
            work = result['remaining_work']<baseline['unmatched'] or result['score']['matched']>baseline['matched']
            outcomes[name] = {**result,'cutoff':cut,'hold_qualified':setting is not None,
                              'historical_quiet_with_auto_or_review':history_count,
                              'passes_gate':setting is not None and exact and work and history_count<=screen}
    atomic_json(output/'development.json',records)
    report = {'state':'completed','fit':fit_summary,'common_candidate_discrimination':statistics,
              'baseline':baseline,'outcomes':outcomes,'hold_selection_sha256':digest(output/'hold-selection.json'),
              'development_sha256':digest(output/'development.json'),'test_accessed':False,'deployed':False,
              'may_not_classify_unmatched_as_true_false_alarm':True,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','evidence','guard','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
