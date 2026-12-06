"""Replay fixed evidence rules for independent AR additions on the old development set."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate, matched_ids
from .ar_three_view_anchor import resolve
from .ar_three_view_observations import CORRELATION_SCREEN, correlation
from .ar_three_view_select import as_mask, conflicts, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, exclusive, now, output_path
from .xrs_coverage import utc


ARMS = ('earlier_magnetic', 'earlier_magnetic_and_prior_srs')


def support_scores(record,hours):
    earlier = record.get('neighbors',{}).get(str(-hours),{})
    current_time = record.get('source_time_utc')
    if not current_time:
        # Upstream verifies the future/earlier frame label. No timestamps can be inferred from missing data.
        before = False
    else:
        measured = correlation(record,-hours)
        before = (measured is not None and earlier.get('observed_utc') is not None
                  and utc(earlier['observed_utc'])<utc(current_time) and measured>=CORRELATION_SCREEN)
    bulletin = record.get('srs',{}).get('prior',{})
    earlier_srs = (bool(bulletin.get('nearby_positions')) and bool(bulletin.get('issued_utc'))
                   and bool(current_time) and utc(bulletin['issued_utc'])<=utc(current_time))
    return {'earlier_magnetic':before,'earlier_magnetic_and_prior_srs':bool(before and earlier_srs)}


def component_identity(component):
    y0,y1,x0,x1 = component.box
    return component.view,(x0,y0,x1,y1),component.area


def run(dataset,corpus,anchor,audit,output):
    output = output_path(output,dataset)
    archive,anchor_report,evidence = (read(folder/'summary.json') for folder in (corpus,anchor,audit))
    if (any(report['state']!='completed' or report['test_accessed'] for report in (archive,anchor_report,evidence))
            or archive['rows_sha256']['development']!=digest(corpus/'development.json')
            or anchor_report['rows_sha256']!=digest(anchor/'rows.json')
            or evidence['cases_sha256']!=digest(audit/'cases.json')
            or evidence['protocol_sha256']!=digest(audit/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('旧开发候选与观测证据身份不符')
    hours = read(audit/'protocol.json')['offset_hours'][1]
    if hours not in (6,12):
        raise ValueError('相邻磁图时距未核验')
    protocol = {'code_sha256':digest(__file__),'anchor_sha256':digest(anchor/'summary.json'),
                'observation_audit_sha256':digest(audit/'summary.json'),'corpus_sha256':digest(corpus/'summary.json'),
                'correlation_floor':CORRELATION_SCREEN,'arms':list(ARMS),'forward_observation_used':False,
                'earlier_hour_offset':-hours,
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('使用独立实验编号复算新证据')
    atomic_json(plan,protocol)
    grouped = {}
    data = SegmentationDataset(dataset,'AR','validation')
    original = {r['uri']:r for r in data.rows}
    cases = read(audit/'cases.json')
    for item in cases:
        data_row = original[item['uri']]
        item['source_time_utc'] = data_row['time_utc']
        identity = item['view_index'],tuple(item['native_bbox']),item['area_pixels']
        group = grouped.setdefault(item['uri'],{})
        if identity in group:
            raise ValueError('同一候选存在重复证据')
        group[identity] = item
    if len(cases)!=37:
        raise ValueError('证据复算必须保留全部37个已登记的独立补检候选')
    expected = {r['uri']:r['arms']['replace_and_add']['score'] for r in read(anchor/'rows.json')}
    rows = []
    for entry in read(corpus/'development.json'):
        uri = entry['uri']
        ref = np.load(data.source(original[uri]['mask_uri']),allow_pickle=False)
        candidates = prepare(corpus/'development'/entry['file'],entry)
        anchors = [c for c in candidates if c.view==0]
        chosen,_ = resolve(candidates,True)
        if pair_regions(as_mask(chosen),ref,'AR')!=expected[uri]:
            raise ValueError('补检基线逐图不能复现')
        new = [c for c in chosen if c.view>0 and not any(conflicts(c,a) for a in anchors)]
        shape = grouped.get(uri,{})
        if {component_identity(c) for c in new}!=shape.keys():
            raise ValueError('独立候选与观测清单范围不同')
        old = matched_ids(entry['scores'][MODELS[0]])
        outcomes = {}
        for arm in ARMS:
            deferred = [c for c in new if not support_scores(shape[component_identity(c)],hours)[arm]]
            withheld = {id(c) for c in deferred}
            result = pair_regions(as_mask([c for c in chosen if id(c) not in withheld]),ref,'AR')
            matched = matched_ids(result)
            outcomes[arm] = {'score':result,'gained':sorted(matched-old),'lost':sorted(old-matched),
                             'automatic_added':len(new)-len(deferred),
                             'deferred_case_ids':[shape[component_identity(c)]['case_id'] for c in deferred]}
        rows.append({'uri':uri,'date':entry['date'],'arms':outcomes})
    if len(rows)!=276:
        raise ValueError('只允许固定开发集')
    baseline = anchor_report['baseline']
    variants = {}
    for arm in ARMS:
        parts = [r['arms'][arm] for r in rows]
        score = totals([r['score'] for r in parts])
        review = sum(len(r['deferred_case_ids']) for r in parts)
        variants[arm] = {'score':score,'passes_automatic_gate':gate(baseline,score),'manual_review':review,
                         'unmatched_plus_review':score['unmatched']+review,
                         'automatic_added':sum(r['automatic_added'] for r in parts),
                         **{k:sum(len(r[k]) for r in parts) for k in ('gained','lost')}}
    atomic_json(output/'rows.json',rows)
    report = {'state':'completed','baseline':baseline,'results':variants,'protocol_sha256':digest(plan),
              'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','anchor','audit','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    with exclusive(output_path(args.output,args.dataset)/'study.lock'):
        print(run(**vars(args)),flush=True)
