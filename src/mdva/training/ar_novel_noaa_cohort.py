"""Build equal-budget AR cohorts that expand weak, small and limb identity coverage."""
import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from scipy.optimize import linear_sum_assignment

from .ar_grouped_cohorts import identities,observation_groups
from .ar_training_coverage import group_names
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest,output_path


def hard_ids(item):
    return {r['noaa'] for r in item['regions'] if r['noaa'] is not None
            and {'weak_measured_small','weak_measured_near_limb'}.intersection(group_names(r))}


def profile(item):
    regions=item['regions']
    return np.array([int(item['date'][:4]),len(regions),sum(r['area']<256 for r in regions),
                     sum(r['radius_fraction']>=.90 for r in regions),np.log1p(sum(r['area'] for r in regions))])


def match_rows(target,options):
    if len(options)<len(target):
        raise ValueError('可匹配的对照组样本不足')
    left=np.array([profile(x) for x in target])
    right=np.array([profile(x) for x in options])
    diff=abs(left[:,None,:]-right[None,:,:])
    cost=diff@np.array([3.,1.,3.,2.,.5])
    rows,cols=linear_sum_assignment(cost)
    return [(target[i],options[j],round(float(cost[i,j]),4)) for i,j in zip(rows,cols,strict=True)]


def run(dataset,training,coverage,output):
    original,inventory_plan=read(training/'protocol.json'),read(coverage/'protocol.json')
    data=read(coverage/'summary.json')
    manifest=digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (original,data,inventory_plan))
            or any(r['manifest_sha256']!=manifest for r in (original,inventory_plan))
            or data['train_sha256']!=digest(coverage/'train.json')):
        raise ValueError('只允许采用核验的原始训练精标资料')
    train=SegmentationDataset(dataset,'AR','train')
    items={r['uri']:r for r in train.rows}
    details={r['uri']:r for r in read(coverage/'train.json')}
    fit,hold=(set(original[k]) for k in ('training_uris','hold_uris'))
    allowed={r['uri'] for g in observation_groups(train.rows) if not hold.intersection(r['uri'] for r in g) for r in g}
    if details.keys()!=items.keys() or len(fit)!=384 or len(hold)!=96 or not fit<=allowed or hold&allowed:
        raise ValueError('训练、留出或物理资料身份不一致')
    original_noaa=set().union(*(identities(items[u]) for u in fit))
    new=[details[u] for u in sorted(allowed-fit)]
    target=[]
    seen=set(original_noaa)
    ranked=sorted(new,key=lambda r:(-len(hard_ids(r)-original_noaa),r['date'],r['uri']))
    for row in ranked:
        selected=hard_ids(row)-seen
        if selected:
            target.append(row)
            seen.update(hard_ids(row))
    if not target:
        raise ValueError('训练留出之外没有额外的弱场目标')
    targets={r['uri'] for r in target}
    add_controls=[r for r in new if r['uri'] not in targets and r['registered_field']
                  and not hard_ids(r) and identities(items[r['uri']])-original_noaa]
    remove_pool=[details[u] for u in sorted(fit) if not hard_ids(details[u])]
    controls=match_rows(target,add_controls)
    removals=match_rows(target,remove_pool)
    remove={r['uri'] for _,r,_ in removals}
    same_base=[u for u in original['training_uris'] if u not in remove]
    common={'base':same_base,'targeted':[r['uri'] for r in target],
            'matched_control':[r['uri'] for _,r,_ in controls],'hold':original['hold_uris']}
    if set(common['targeted']) & set(common['matched_control']):
        raise ValueError('新增对照图发生重叠')
    rows=[]
    for (t,c,cost),(_,removed,removed_cost) in zip(controls,removals,strict=True):
        rows.append({'target':t['uri'],'control':c['uri'],'removed':removed['uri'],
                     'target_new_weak_noaa':sorted(hard_ids(t)-original_noaa),
                     'control_cost':cost,'removed_cost':removed_cost,
                     'target_profile':profile(t).tolist(),'control_profile':profile(c).tolist(),
                     'removed_profile':profile(removed).tolist()})
    result={'state':'completed','selection':common,'matched_examples':rows,'replacements':len(target),
            'new_hard_noaa':len(seen-original_noaa),'training_images_per_arm':len(same_base)+len(target),
            'benchmark':'Same 384-image budget and unchanged 96 training hold. Sources drawn exclusively from the original train split.',
            'limits':'Not new to the historical base model. Cohorts differ in selected weak structures; remaining geometry mismatch is reported.',
            'input_sha256':digest(coverage/'train.json'),'training_protocol_sha256':digest(training/'protocol.json'),
            'manifest_sha256':manifest,'code_sha256':digest(__file__),'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','coverage','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    report=run(**vars(args))
    print({k:report[k] for k in ('replacements','new_hard_noaa','training_images_per_arm')},flush=True)
