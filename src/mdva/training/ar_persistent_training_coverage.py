"""Audit how often the most persistent AR error classes occur in actual training."""
import argparse
from collections import Counter,defaultdict
from pathlib import Path

from .ar_training_coverage import group_names
from .ar_grouped_cohorts import observation_groups
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest,output_path


def tally(rows):
    bins=defaultdict(list)
    for frame in rows:
        for region in frame['regions']:
            for name in group_names(region):
                bins[name].append((frame['date'],region['noaa']))
    return {k:{'regions':len(v),'dates':len({day for day,_ in v}),
               'distinct_noaa':len({n for _,n in v if n is not None})} for k,v in bins.items()}


def run(dataset,coverage,training,stability,magnetic,output):
    inventory,inventory_plan=read(coverage/'summary.json'),read(coverage/'protocol.json')
    learned=read(training/'protocol.json')
    repeat,fields=read(stability/'summary.json'),read(magnetic/'summary.json')
    manifest=digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (inventory,inventory_plan,learned,repeat,fields))
            or any(r['manifest_sha256']!=manifest for r in (inventory_plan,learned))
            or inventory['train_sha256']!=digest(coverage/'train.json')
            or repeat['per_reference_sha256']!=digest(stability/'per-reference.json')
            or fields['cases_sha256']!=digest(magnetic/'cases.json')):
        raise ValueError('训练存档和重复漏检记录必须匹配冻结清单')
    catalog=read(coverage/'train.json')
    train=SegmentationDataset(dataset,'AR','train')
    names={r['uri'] for r in train.rows}
    fit,hold=(set(learned[n]) for n in ('training_uris','hold_uris'))
    if len(catalog)!=3087 or {r['uri'] for r in catalog}!=names or not (fit|hold)<=names or fit&hold:
        raise ValueError('只允许冻结训练图及其留出组')
    groups=[{r['uri'] for r in g} for g in observation_groups(train.rows)]
    if any(group&fit and group&hold for group in groups):
        raise ValueError('训练和留出不得共享传递日期或活动区分组')
    distinct_groups=[g for g in groups if not (fit|hold)&g]
    independent=set().union(*distinct_groups)
    lanes={'full':catalog,'fine_tune':[r for r in catalog if r['uri'] in fit],
           'training_hold':[r for r in catalog if r['uri'] in hold],
           'outside_fine_tune_and_hold_groups':[r for r in catalog if r['uri'] in independent]}
    counts={k:{'images':len(v),'targets':tally(v)} for k,v in lanes.items()}
    counts['outside_fine_tune_and_hold_groups']['observation_groups']=len(distinct_groups)
    missing=[r for r in read(stability/'per-reference.json') if not r['matched_seeds']]
    measured={(r['uri'],r['reference']):r for r in read(magnetic/'cases.json')['persistent_zero']}
    cross=Counter()
    for r in missing:
        cross['all']+=1
        for name in ('small','near_limb','small_near_limb'):
            cross[name]+=int(name in r['groups'])
        field=measured.get((r['uri'],r['reference']),{})
        if field:
            cross['zero_overlap']+=1
            if field['state']=='measured':
                cross['zero_overlap_measured']+=1
                if field['absolute_p95_gauss']<=200.:
                    cross['zero_overlap_weak']+=1
                    cross['zero_overlap_weak_small']+=int('small' in r['groups'])
                    cross['zero_overlap_weak_near_limb']+=int('near_limb' in r['groups'])
    if cross['all']!=169 or cross['zero_overlap']!=66:
        raise ValueError('重复漏检与此前记录不一致')
    result={'state':'completed','training':counts,'repeated_misses':dict(cross),
            'scope':'Counts reflect available measured fields, not all weak-field samples. Development is used only to diagnose coverage.',
            'receipts':{p.name:digest(p/'summary.json') for p in (coverage,stability,magnetic)},
            'code_sha256':digest(__file__),
            'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','coverage','training','stability','magnetic','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    outcome=run(**vars(args))
    print(outcome['repeated_misses'],flush=True)
