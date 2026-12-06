"""Replay prior-day AR candidate transport using the two registered HMI frames."""
import argparse
from collections import Counter
from datetime import datetime,timedelta
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation,find_objects,label

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import inverse_disk,projected_disk,carrington_drift,compare_fields
from .ar_hmi_registration import fits_field
from .ar_protected_merge import matched_ids,gate
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json
from .hmi_source_audit import tai_utc
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import digest,now,output_path


def proposals(prior,previous,current,seconds,occupied):
    prev_header,prev_registration,prev_field = previous
    header,registration,field = current
    y,x = np.ogrid[:1024,:1024]
    lat,lon,visible = inverse_disk(x,y,header,registration)
    px,py,prior_visible = projected_disk(lat,lon+carrington_drift(lat,-seconds),prev_header,prev_registration)
    valid = np.isfinite(px)&np.isfinite(py)&(visible>0)&(prior_visible>0)
    xx,yy = [np.where(valid,v,-2).astype(np.float32) for v in (px,py)]
    candidates = cv2.remap(prior.astype(np.uint16),xx,yy,cv2.INTER_NEAREST,borderMode=cv2.BORDER_CONSTANT)
    tracked = cv2.remap(prev_field.astype(np.float32),xx,yy,cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT,borderValue=float('nan'))
    blocked = binary_dilation(occupied)
    output = []
    for identifier,box in enumerate(find_objects(candidates),1):
        if box is None:
            continue
        cut = candidates[box]==identifier
        if (blocked[box]&cut).any() or label(cut)[1]!=1:
            continue
        current_pixels,prior_pixels = field[box][cut],tracked[box][cut]
        evidence = compare_fields(current_pixels,prior_pixels,np.ones(cut.sum(),dtype=bool))
        output.append((box,cut,evidence))
    return output


def run(dataset,candidate,physical,trial,output):
    cv2.setNumThreads(1)
    receipt,version,parent = read(candidate/'summary.json'),read(candidate/'candidate.json'),read(trial/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (receipt,version,parent)) or version['data_sha256']!=manifest
            or version['source_sha256']!=digest(trial/'summary.json')
            or parent['development_sha256']!=digest(trial/'development.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json') or receipt['version_sha256']!=digest(candidate/'candidate.json')):
        raise ValueError('候选掩膜与冻结的开发结果不匹配')
    pools,sources = training_pool(physical,manifest)
    physical_rows = pools['validation']
    seed = {r['uri']:r for r in read(candidate/'masks.json')}
    baseline = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(trial/'development.json')}
    dev = SegmentationDataset(dataset,'AR','validation')
    if len(dev)!=276 or set(seed)!=set(baseline) or set(seed)!={r['uri'] for r in dev.rows}:
        raise ValueError('逐图资料未对齐')
    protocol = {'code_sha256':digest(__file__),'upstream':sources,'candidate_sha256':receipt['version_sha256'],
                'hypothesis':'Yesterday independently projected by differential rotation; disjoint new objects only.',
                'hours_before':[18,30],'correlation_min':.6,'arms':['projection','magnetic_repeat'],
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('前日磁图复核规则已冻结')
    atomic_json(plan,protocol)

    @lru_cache(2)
    def frame(uri):
        item = physical_rows[uri]
        src = item['folder']/item['source']['filename']
        if digest(src)!=item['source']['sha256']:
            raise ValueError('原始磁图身份变化')
        _,head = fits_field(src)
        if tai_utc(head['T_REC'])!=datetime.fromisoformat(item['time_utc']) or int(head['QUALITY'])!=0:
            raise ValueError('磁图时刻或质量不符')
        return head,item['registration'],validate_field(item)

    @lru_cache(2)
    def mask(uri):
        entry=seed[uri]
        path=candidate/entry['asset']
        if entry['mask_sha256']!=digest(path):
            raise ValueError('候选掩膜身份变化')
        with Image.open(path) as image:
            return np.array(image)

    times = sorted((datetime.fromisoformat(r['time_utc']),r['uri']) for r in dev.rows)
    refs = {r['uri']:r for r in dev.rows}
    rows = []
    for stamp,uri in times:
        prior = [(s,u) for s,u in times if timedelta(hours=18)<=stamp-s<=timedelta(hours=30)]
        options = []
        reason = 'prior_observation_unavailable_or_ambiguous'
        old = mask(uri)>0
        if len(prior)==1:
            s,u = prior[0]
            reason = 'registration_unavailable'
            if u in physical_rows and uri in physical_rows:
                if any(datetime.fromisoformat(physical_rows[k]['time_utc'])!=ts for k,ts in ((u,s),(uri,stamp))):
                    raise ValueError('配准源与开发清单时间不同')
                options = proposals(mask(u),frame(u),frame(uri),(stamp-s).total_seconds(),old)
                reason = 'evaluated'
        arms = {}
        # Ground truth is read strictly after proposals are formed.
        truth = np.load(dev.source(refs[uri]['mask_uri']),allow_pickle=False) if options else None
        for arm in protocol['arms']:
            expanded = old.copy()
            banned = binary_dilation(old)
            additions = []
            for box,cut,evidence in options:
                if arm=='magnetic_repeat' and (evidence.get('signed_correlation') or 0)<protocol['correlation_min']:
                    continue
                if (banned[box]&cut).any():
                    continue
                expanded[box]|=cut
                banned=binary_dilation(expanded)
                additions.append({'bbox_yxyx':[box[0].start,box[1].start,box[0].stop,box[1].stop],'evidence':evidence})
            score = pair_regions(expanded,truth,'AR') if additions else baseline[uri]
            if score['candidates']!=baseline[uri]['candidates']+len(additions):
                raise ValueError('新增候选触碰了原区域')
            old_ids,new_ids = matched_ids(baseline[uri]),matched_ids(score)
            arms[arm] = {'score':score,'gained':sorted(new_ids-old_ids),'lost':sorted(old_ids-new_ids),'additions':additions}
        rows.append({'uri':uri,'prior_uri':prior[0][1] if len(prior)==1 else None,'availability':reason,'arms':arms})
    scores = {}
    original = totals(list(baseline.values()))
    for arm in protocol['arms']:
        values = [r['arms'][arm] for r in rows]
        score = totals([v['score'] for v in values])
        scores[arm] = {'score':score,'added':sum(len(v['additions']) for v in values),
                       'gained':sum(len(v['gained']) for v in values),'lost':sum(len(v['lost']) for v in values),
                       'eligible':gate(original,score)}
    atomic_json(output/'development.json',rows)
    result = {'state':'completed','baseline':original,'arms':scores,'availability':dict(Counter(r['availability'] for r in rows)),
              'rows_sha256':digest(output/'development.json'),'protocol_sha256':digest(plan),'test_accessed':False,
              'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','physical','trial','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
