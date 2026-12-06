"""Explain unmatched protected AR candidates and misses in the frozen development set."""

from __future__ import annotations

import argparse
from collections import Counter
from itertools import combinations
from pathlib import Path

import numpy as np

from .ar_candidate_field_policy import geometry
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def classify(item):
    hits,valid,_ = geometry(item)
    areas = np.asarray(item['reference_areas'],dtype=int)
    baseline = item['baseline']['matching_regions']
    matched_candidate = {row['candidate']-1 for row in baseline}
    matched_reference = {row['reference'] for row in baseline}
    reference_ids = item['reference_ids']
    candidates,misses = [],[]
    for i,source in enumerate(item['candidates']):
        if i in matched_candidate:
            continue
        overlap = hits[i]
        adjacent = int(np.count_nonzero(overlap))
        if adjacent==0:
            category = 'no_reference_overlap'
            best = None
        else:
            index = int(np.argmax(overlap))
            eligible = valid[i].any()
            reference_coverage = bool(4*overlap[index]>=3*areas[index])
            candidate_coverage = bool(2*overlap[index]>=source['area'])
            best = reference_ids[index]
            if eligible:
                category = 'eligible_but_not_assigned'
            elif adjacent>1:
                category = 'overlaps_multiple_references'
            elif candidate_coverage and not reference_coverage:
                category = 'fragment_of_matched_reference' if best in matched_reference else 'fragment_of_missed_reference'
            elif reference_coverage and not candidate_coverage:
                category = 'covers_reference_but_overwide'
            else:
                category = 'both_coverage_tests_below_gate'
        candidates.append({'id':i+1,'area':source['area'],'bbox':source['bbox'],'category':category,'best_reference':best})
    for j,(reference,area) in enumerate(zip(reference_ids,areas,strict=True)):
        if reference in matched_reference:
            continue
        overlap = hits[:,j]
        total = int(overlap.sum())
        best = int(overlap.max(initial=0))
        if total==0:
            category = 'no_predicted_pixels'
        elif 4*total<3*area:
            category = 'combined_coverage_under_75'
        elif 4*best<3*area:
            category = 'fragmented_across_candidates'
        elif valid[:,j].any():
            category = 'eligible_but_not_assigned'
        else:
            category = 'candidate_coverage_under_50'
        misses.append({'reference':reference,'area':int(area),'category':category,
                       'maximum_single_coverage':best/int(area),'combined_coverage':total/int(area)})
    return candidates,misses


def box_gap(first,second):
    y0,y1,x0,x1 = first
    y2,y3,x2,x3 = second
    return max(y0-y3,y2-y1,0)+max(x0-x3,x2-x1,0)


def largest_box_gap(group):
    """Optimistic bottleneck distance to link all boxes, before inspecting the bitmaps."""
    reached = {0}
    worst = 0
    while len(reached)<len(group):
        gap,next_index = min((box_gap(group[i]['bbox'],group[j]['bbox']),j)
                             for i in reached for j in range(len(group)) if j not in reached)
        reached.add(next_index)
        worst = max(worst,gap)
    return worst


def fragment_feasibility(item, misses):
    protected = {r['candidate']-1 for r in item['baseline']['matching_regions']}
    cases = []
    for missed in misses:
        if missed['category']!='fragmented_across_candidates':
            continue
        region = item['reference_ids'].index(missed['reference'])
        pool = [(i,c) for i,c in enumerate(item['candidates']) if i not in protected and c['hits'][region]]
        choices = []
        for n in range(2,min(4,len(pool))+1):
            for group in combinations(pool,n):
                ids,components = zip(*group,strict=True)
                hits = sum(c['hits'][region] for c in components)
                area = sum(c['area'] for c in components)
                if 4*hits>=3*missed['area'] and 2*hits>=area:
                    choices.append((largest_box_gap(components),n,ids))
        best = min(choices,default=None)
        cases.append({'reference':missed['reference'],'best_box_gap':best[0] if best else None,
                      'candidate_ids':[i+1 for i in best[2]] if best else []})
    return cases


def run(dataset,evidence,output,merge_feasibility=False):
    source = read(evidence/'summary.json')
    plan = read(evidence/'protocol.json')
    if (source['state']!='completed' or source['test_accessed'] or plan['test_accessed']
            or plan['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or source['protocol_sha256']!=digest(evidence/'protocol.json')
            or any(source['parts'][part]['rows_sha256']!=digest(evidence/(part+'.json'))
                   for part in ('hold','development'))):
        raise ValueError('只能读取冻结的固定开发候选')
    if merge_feasibility:
        by_split = {}
        for part in ('hold','development'):
            evaluated = [{'uri':item['uri'],'date':item['date'],**case}
                         for item in read(evidence/(part+'.json')) for case in fragment_feasibility(item,classify(item)[1])]
            areas = [c['best_box_gap'] for c in evaluated if c['best_box_gap'] is not None]
            by_split[part] = {'fragmented':len(evaluated),'area_feasible':len(areas),
                             'box_gaps_within':{str(t):sum(gap<=t for gap in areas) for t in (4,8,12,16,24)},
                             'cases':evaluated}
        result = {'state':'completed','splits':by_split,'evidence_sha256':digest(evidence/'summary.json'),
                  'scope':'Reference-guided geometry check. A bounding-box gap is an optimistic estimate. '
                          'Added bridge pixels, exact topology, and candidate decisions are not evaluated.',
                  'test_accessed':False,'deployed':False,'updated_utc':now()}
        atomic_json(output/'merge-opportunity.json',result)
        return result
    rows = []
    for item in read(evidence/'development.json'):
        unmatched,misses = classify(item)
        if (len(unmatched),len(misses))!=(item['baseline']['unmatched'],item['baseline']['unmatched_references']):
            raise ValueError('分型未覆盖全部未匹配候选与漏检实例')
        rows.append({'uri':item['uri'],'date':item['date'],'unmatched':unmatched,'misses':misses})
    candidates = [r for row in rows for r in row['unmatched']]
    misses = [r for row in rows for r in row['misses']]
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','images':len(rows),'unmatched':len(candidates),'missed':len(misses),
              'unmatched_causes':dict(Counter(r['category'] for r in candidates)),
              'miss_causes':dict(Counter(r['category'] for r in misses)),
              'small_miss_causes':dict(Counter(r['category'] for r in misses if r['area']<256)),
              'reason_scope':'Overlap with the reference only; no physical background label.',
              'test_accessed':False,'deployed':False,'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','evidence','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    parser.add_argument('--merge-feasibility',action='store_true')
    args = parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
