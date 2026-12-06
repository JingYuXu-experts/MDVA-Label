"""Check whether an apparent new candidate repeats an already covered SHARP patch."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np

from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_three_view_anchor import resolve
from .ar_three_view_evidence_policy import component_identity
from .ar_three_view_select import as_mask, conflicts, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


def fraction(patch, component):
    y0,y1,x0,x1 = component.box
    return np.count_nonzero(patch[y0:y1,x0:x1]&component.patch)/component.area


def run(dataset,corpus,audit,sharp,anchor,physical,output):
    output = output_path(output,dataset)
    anchor_report,sharp_report,review = (read(p/'summary.json') for p in (anchor,sharp,audit))
    archive = read(corpus/'summary.json')
    if (any(r['test_accessed'] for r in (anchor_report,sharp_report,review,archive))
            or sharp_report['cases_sha256']!=digest(sharp/'cases.json') or review['cases_sha256']!=digest(audit/'cases.json')
            or anchor_report['rows_sha256']!=digest(anchor/'rows.json')
            or archive['rows_sha256']['development']!=digest(corpus/'development.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只能回放已登记旧开发情况')
    supported = {r['case_id']:r for r in read(sharp/'cases.json') if r['state']=='same_time_patch_covers_half'}
    by_image = defaultdict(list)
    for row in read(audit/'cases.json'):
        if row['case_id'] in supported:
            by_image[row['uri']].append(row)
    pools,_ = allocate(physical)
    data = SegmentationDataset(dataset,'AR','validation')
    source = {r['uri']:r for r in data.rows}
    old = {r['uri']:r['arms']['replace_and_add']['score'] for r in read(anchor/'rows.json')}
    rows,change = [],[]
    for r in read(corpus/'development.json'):
        uri = r['uri']
        if uri not in by_image:
            rows.append(old[uri])
            continue
        candidates = prepare(corpus/'development'/r['file'],r)
        chosen,_ = resolve(candidates,True)
        originals = [v for v in candidates if v.view==0]
        added = [v for v in chosen if not any(conflicts(v,a) for a in originals)]
        addition_ids = {id(v) for v in added}
        existing = [v for v in chosen if id(v) not in addition_ids]
        ready = pools['validation'][uri]
        stamp = datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        folder = sharp/'sources'/ready['source']['nominal_tai']
        record = ready['source']
        _,header,_,_ = checked_frame(ready['folder']/record['filename'],record,stamp)
        aligned = ready['folder']/'aligned-los.npy'
        if digest(aligned)!=ready['array_sha256']:
            raise ValueError('磁场配准材料变化')
        field = np.load(aligned,allow_pickle=False)
        patches,_ = intake(stamp,folder,True)
        patch_by_id = {p['metadata']['HARPNUM']:p for p in patches}
        references = np.load(data.source(source[uri]['mask_uri']),allow_pickle=False)
        if pair_regions(as_mask(chosen),references,'AR')!=old[uri]:
            raise ValueError('基线掩膜要逐图匹配')
        removed = set()
        for case in by_image[uri]:
            included = supported[case['case_id']]['overlaps'][0]
            footprint,check = evaluate_patch(patch_by_id[included['harp']],folder,field,header,ready['registration'],True)
            if check['state']!='co_registered':
                raise ValueError('已核验补丁不能复算')
            key = case['view_index'],tuple(case['native_bbox']),case['area_pixels']
            candidate, = (c for c in added if component_identity(c)==key)
            if fraction(footprint,candidate)<.5:
                raise ValueError('候选覆盖和已有报告不同')
            overlap = [fraction(footprint,component) for component in existing]
            has_shared_patch = max(overlap,default=0.)>=.5
            if has_shared_patch:
                removed.add(id(candidate))
            change.append({'case_id':case['case_id'],'uri':uri,'harp':included['harp'],
                           'max_existing_candidate_fraction_in_same_patch':max(overlap,default=0.),
                           'matching_reference':case['matched_reference'],
                           'routed_to_manual_review':has_shared_patch})
        rows.append(pair_regions(as_mask([c for c in chosen if id(c) not in removed]),references,'AR'))
    audited = len(change)
    if len(rows)!=276 or audited!=len(supported):
        raise ValueError('复算或候选范围异常')
    n = sum(r['routed_to_manual_review'] for r in change)
    automatic = totals(rows)
    report = {'state':'completed','audited_shared_patch_candidates':audited,
              'review_candidates':n,'automatic':automatic,'unmatched_plus_manual_review':automatic['unmatched']+n,
              'policy_uses_manual_masks':False,'retrospective_only':True,'test_accessed':False,'deployed':False,
              'source_sha256':digest(sharp/'summary.json'),'rows_sha256':None,'updated_utc':now()}
    atomic_json(output/'cases.json',change)
    report['rows_sha256'] = digest(output/'cases.json')
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','audit','sharp','anchor','physical','output'):
        p.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(p.parse_args())),flush=True)
