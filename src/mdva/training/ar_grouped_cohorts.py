"""Freeze nested AR training cohorts without splitting dates or NOAA groups."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def identities(row):
    return {i for i in row['noaa_ids'] if isinstance(i,int) and i>0}


def observation_groups(rows):
    parents = {row['date']:row['date'] for row in rows}

    def root(day):
        while parents[day]!=day:
            parents[day] = parents[parents[day]]
            day = parents[day]
        return day

    first_day = {}
    for row in rows:
        day = row['date']
        for region in sorted(identities(row)):
            parents[root(day)] = root(first_day.setdefault(region,day))
    groups = defaultdict(list)
    for row in rows:
        groups[root(row['date'])].append(row)
    return sorted(groups.values(),key=lambda g: (-len(g),g[0]['date']))


def subset_choice(groups, seed):
    """Search label-free group assignments that approximate annual data coverage."""
    total = sum(map(len,groups))
    target25,target50 = round(total*.25),round(total*.50)
    years = sorted({row['date'][:4] for g in groups for row in g})
    years_by_group = [Counter(row['date'][:4] for row in g) for g in groups]
    matrix = np.array([[counts[y] for y in years] for counts in years_by_group])
    overall = matrix.sum(0)/total
    size = list(map(len,groups))
    ids = [i for i,n in enumerate(size) if n <= max(target25,target50-target25)]
    rng = np.random.default_rng(seed)
    best = None
    for _ in range(4096):
        first, second = [], []
        n_first = n_second = 0
        for index in rng.permutation(ids).tolist():
            n = size[index]
            if n_first+n <= target25:
                first.append(index)
                n_first += n
            elif n_second+n <= target50-target25:
                second.append(index)
                n_second += n
        if not first or not second:
            continue
        score = (target50-n_first-n_second + target25-n_first,
                 float(np.abs(matrix[first].sum(0)/n_first-overall).sum()
                   + np.abs(matrix[first+second].sum(0)/(n_first+n_second)-overall).sum()))
        if best is None or score<best[0]:
            best = score,first,first+second
    if best is None or best[0][0] > total*.02:
        raise ValueError('NOAA分组后无法得到接近目标数量的嵌套子集')
    return {'25':sorted(best[1]),'50':sorted(best[2]),'100':list(range(len(groups)))}


def register(dataset, output, seed):
    output = output_path(output,dataset)
    groups = observation_groups(SegmentationDataset(dataset,'AR','train').rows)
    arms = subset_choice(groups,seed)
    seen = set()
    for arm,selection in arms.items():
        if not seen<=set(selection):
            raise ValueError('训练子集不是嵌套的')
        seen = set(selection)
    descriptions = []
    for group in groups:
        counts = Counter(row['date'][:4] for row in group)
        descriptions.append({'first_date':min(row['date'] for row in group),
            'last_date':max(row['date'] for row in group),'years':dict(sorted(counts.items())),
            'noaa_ids':sorted(set().union(*(identities(row) for row in group))),
            'uris':[row['uri'] for row in group]})
    summary = {}
    for arm,indices in arms.items():
        rows = [row for i in indices for row in groups[i]]
        summary[arm] = {'images':len(rows),'groups':len(indices),
            'distinct_noaa_ids':len(set().union(*(identities(row) for row in rows))),
            'years':dict(sorted(Counter(row['date'][:4] for row in rows).items())),
            'under256_reference_objects':sum(1 for row in rows for i,n in row['mask_statistics']['pixels'].items() if int(i)>0 and n<256)}
    plan = {'seed':seed,'manifest_sha256':digest(dataset/'manifest-hashes.json'),'code_sha256':digest(__file__),
            'split':'train','groups':descriptions,'arms':arms,'summary':summary,
            'warning':'Whole connected groups keep dates and NOAA IDs together. The largest group cannot enter the smaller nested cohorts; report annual distributions and avoid attributing all differences to sample count.',
            'test_accessed':False}
    path = output/'cohorts.json'
    if path.exists():
        previous = read(path)
        if {k:v for k,v in previous.items() if k!='created_utc'}!=plan:
            raise ValueError('训练子集已冻结；改变必须用新研究目录')
        return previous
    plan['created_utc'] = now()
    atomic_json(path,plan)
    return plan


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--seed',type=int,default=17)
    args = parser.parse_args()
    print(register(args.dataset,args.output,args.seed)['summary'],flush=True)
