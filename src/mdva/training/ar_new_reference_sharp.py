"""Check external HARP evidence for each frozen AR training candidate."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import re

import numpy as np

from .ar_hmi_registration import SIZE, sample
from .ar_new_reference_intake import REGISTRATION
from .ar_new_reference_pairs import load_observation, load_proposal
from .ar_sharp_assist_audit import SEGMENTS, capture, catalog, evaluate_patch
from .durable import atomic_json
from .journal import read
from .runtime import digest, exclusive, now, output_path


def announced_ids(value):
    return {int(v) for v in re.split(r'[,\s]+', value) if v.isdigit() and int(v)>=10000}


def retrieve(item, output):
    identifier, row = item
    stamp = row['source']['nominal_tai']
    time = datetime.strptime(stamp,'%Y%m%d_%H%M%S')
    folder = output/'sources'/stamp/str(identifier)
    try:
        entries,receipt = catalog(time,folder)
    except (OSError,ValueError,KeyError) as error:
        return [],folder,{'state':'catalog_unavailable','reason':str(error)}
    supported = [r for r in entries if identifier in announced_ids(r['metadata']['NOAA_ARS'])]
    receipt = {**receipt,'state':'catalog_read','all_patches':len(entries),'numbered_patches':len(supported)}
    for record in supported:
        meta = record['metadata']
        if int(meta['QUALITY'],16)!=0:
            record['skipped'] = 'source_quality'
            continue
        for kind in ('bitmap','magnetogram'):
            segment = record['files'].get(kind)
            if not segment:
                record['skipped'] = 'segment_unavailable'
                break
            filename = f'{meta["HARPNUM"]}-{kind}.fits'
            try:
                segment.update(capture(segment['url'],folder/filename,SEGMENTS[kind]),filename=filename)
            except (OSError,ValueError) as error:
                record.update(skipped='download_failed',reason=str(error))
                break
    return supported,folder,receipt


def coverage(proposal, footprint, window):
    shared = int(np.count_nonzero(proposal&footprint[window]))
    return {'proposal_coverage':shared/int(np.count_nonzero(proposal)),
            'harp_coverage':shared/int(np.count_nonzero(footprint)),
            'overlap_pixels':shared}


def assess(item, products, intake, archives):
    identifier,observation = item
    entries,folder,receipt = products
    row = {'noaa':identifier,'observed_utc':observation['source_time'],
           'proposal_sha256':observation['proposal_sha256'],'catalog':receipt,
           'training_approved':False,'patches':[]}
    if receipt['state']!='catalog_read':
        return {**row,'state':'source_unavailable'}
    if not entries:
        return {**row,'state':'no_same_noaa_patch'}
    proposal,bounds,_ = load_proposal(intake,observation)
    raw,header,grid,observed = load_observation(archives,observation)
    if observed.isoformat()!=observation['source_time']:
        raise ValueError('两方观测时刻身份不一致')
    yy,xx = np.mgrid[:SIZE,:SIZE]
    field = sample(raw,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],xx,yy)
    x0,y0,x1,y1 = bounds
    window = (slice(y0,y1),slice(x0,x1))
    accepted = []
    for record in entries:
        meta = record['metadata']
        patch = {'harp':meta['HARPNUM'],'noaa_in_harp':sorted(announced_ids(meta['NOAA_ARS'])),
                 'release_time':meta['DATE']}
        try:
            projected,result = evaluate_patch(record,folder,field,header,REGISTRATION,True)
        except (OSError,ValueError,KeyError) as error:
            row['patches'].append({**patch,'state':'patch_invalid','reason':str(error)})
            continue
        patch.update(result)
        if result['state']=='co_registered':
            patch.update(coverage(proposal,projected,window))
            accepted.append(patch)
        row['patches'].append(patch)
    if not accepted:
        return {**row,'state':'no_verified_alignment'}
    best = max(accepted,key=lambda r:r['proposal_coverage'])
    if best['noaa_in_harp']==[identifier] and best['proposal_coverage']>=.50 and best['harp_coverage']>=.15:
        state = 'same_noaa_and_spatial_support'
    elif best['noaa_in_harp']!=[identifier]:
        state = 'shared_patch_manually_review'
    else:
        state = 'same_noaa_extent_disagrees'
    return {**row,'state':state,'best_patch':best}


def run(intake, pairs, archives, output):
    report,evidence = (read(path/'summary.json') for path in (intake,pairs))
    if (report['test_accessed'] or evidence['test_accessed'] or evidence['intake_sha256']!=digest(intake/'summary.json')
            or report['rows_sha256']!=digest(intake/'rows.json') or evidence['rows_sha256']!=digest(pairs/'rows.json')):
        raise ValueError('候选训练观测未封存')
    priority = {r['noaa'] for r in read(pairs/'rows.json') if r['state']=='comparable_support'}
    study = [(r['noaa'],obs) for r in read(intake/'rows.json') for obs in r['observations']
             if obs['state']=='proposal_for_review']
    study.sort(key=lambda record:(record[0] not in priority,record[0],record[1]['source_time']))
    plan = {'code_sha256':digest(__file__),'selection':[[k,r['source_time']] for k,r in study],
            'intake_sha256':digest(intake/'summary.json'),'pairs_sha256':digest(pairs/'summary.json'),
            'scope':'Retrospective auxiliary patch support. No independent boundary approval or real-time availability asserted.',
            'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('SHARP核验范围有变化')
    atomic_json(path,plan)
    rows = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = pool.map(lambda r:retrieve(r,output),study)
        for i,(item,product) in enumerate(zip(study,tasks,strict=True),1):
            rows.append(assess(item,product,intake,archives))
            atomic_json(output/'progress.json',{'state':'running','processed':i,'total':len(study),'updated_utc':now()})
    atomic_json(output/'rows.json',rows)
    stats = {name:dict(Counter(r['state'] for r in rows if (r['noaa'] in priority)==prior))
             for name,prior in (('priority',True),('others',False))}
    value = {'state':'completed','observations':len(rows),'candidate_states_by_priority':stats,
             'candidate_noaa_with_spatial_support':sorted({r['noaa'] for r in rows if r['state']=='same_noaa_and_spatial_support'}),
             'approved_training_references':0,'test_accessed':False,'rows_sha256':digest(output/'rows.json'),
             'protocol_sha256':digest(path),'updated_utc':now()}
    atomic_json(output/'summary.json',value)
    atomic_json(output/'progress.json',{'state':'completed','processed':len(rows),'total':len(rows),'updated_utc':now()})
    return value


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','intake','pairs','output'):
        p.add_argument('--'+key,type=Path,required=True)
    p.add_argument('--archives',type=Path,nargs='+',required=True)
    args = p.parse_args()
    output = output_path(args.output,args.dataset)
    with exclusive(output/'study.lock'):
        try:
            print(run(args.intake,args.pairs,args.archives,output),flush=True)
        except Exception as error:
            atomic_json(output/'progress.json',{'state':'failed','reason':str(error),'updated_utc':now()})
            raise
