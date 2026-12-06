"""Cross-check recurring unmatched training structures against archived NOAA locations."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from .ar_hmi_candidate_neighbors import checked_frame, nearby, reports
from .ar_hmi_registration import review
from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_srs_availability import lookup_day, utc
from .journal import read
from .runtime import digest, now, output_path


def run(dataset, evidence, output):
    report = read(evidence/'summary.json')
    plan = read(evidence/'protocol.json')
    if (report['test_accessed'] or report['state']!='completed'
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or report['protocol_sha256']!=digest(evidence/'protocol.json')
            or report['cases_sha256']!=digest(evidence/'cases.json')):
        raise ValueError('NOAA位置复核的训练资料指纹不符')
    data = SegmentationDataset(dataset,'AR','train')
    known = {row['uri']:row for row in data.rows}
    results = []
    for case in read(evidence/'cases.json'):
        if case['review_state']!='repeated_magnetic_structure_pending_review':
            continue
        original = known[case['uri']]
        source = case['same_time_fits']['receipt']
        lookup = source['nominal_tai']
        stamp = datetime.strptime(lookup,'%Y%m%d_%H%M%S')
        raw = evidence/'archive'/lookup
        directory = output/'pairs'/lookup
        _,header,_,observed = checked_frame(raw/source['filename'],source,stamp)
        pair = review(data,original,'train',directory,raw)
        if (pair['state']!='display_alignment_supported'
                or pair['array_sha256']!=case['same_time_fits']['aligned_sha256']):
            raise ValueError('NOAA位置映射必须使用已核验配准')
        time = utc(original['time_utc'])
        records = reports(lookup_day(time),output/'srs',observed,header,pair['registration'],None)
        relation = {}
        for key,item in records.items():
            if 'positions' in item:
                relation[key] = {**{k:v for k,v in item.items() if k!='positions'},
                                 'all_visible_positions':len(item['positions']),
                                 'nearby_positions':nearby(item['positions'],case['bbox_xyxy'])}
            else:
                relation[key] = item
        results.append({'id':case['id'],'uri':case['uri'],'time_utc':original['time_utc'],
                        'nearby_official_positions':relation,'review_state':'awaiting_independent_review'})
    if len(results)!=report['case_states'].get('repeated_magnetic_structure_pending_review',0):
        raise ValueError('复核应涵盖所有有跨时刻支持的候选')
    atomic_json(output/'rows.json',results)
    summary = {'state':'completed','cases':len(results),'cases_with_nearby_positions':sum(any(
        item.get('nearby_positions') for item in row['nearby_official_positions'].values()) for row in results),
        'cases_with_both_bulletins':sum(all('issued_utc' in item for item in row['nearby_official_positions'].values())
                                        for row in results),
        'rows_sha256':digest(output/'rows.json'),'evidence_sha256':digest(evidence/'summary.json'),
        'confirmed_backgrounds':0,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','evidence','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
