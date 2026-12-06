"""Check whether independent AR number candidates duplicate existing training masks."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import map_coordinates

from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import carrington_drift, checked_frame, inverse_disk, projected_disk
from .ar_hmi_registration import FILENAME, register, sample, snapshot
from .ar_new_reference_intake import REGISTRATION
from .ar_new_reference_pairs import load_observation, load_proposal
from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_region_join import load_region_mapping
from .forecast_srs_availability import utc
from .journal import read
from .runtime import digest, exclusive, now, output_path


def old_archive(item, ready, output):
    if not item:
        return None,None
    if ready:
        path = ready['folder']/ready['source']['filename']
        return (path,ready['source']),None
    stamp = FILENAME.fullmatch(Path(item['uri']).name)[1]
    try:
        return snapshot(item,output/'sources'/stamp),None
    except (OSError,ValueError,KeyError) as error:
        return None,str(error)


def geometry(proposal, physical, earlier, record, visible, projected_xy, old_field):
    finite = visible&np.isfinite(physical)&np.isfinite(old_field)&proposal
    usable = np.count_nonzero(finite)/np.count_nonzero(proposal)
    corr = None
    if usable>=.90 and np.count_nonzero(finite)>=64:
        a,b = np.clip(physical[finite],-300,300),np.clip(old_field[finite],-300,300)
        if min(float(a.std()),float(b.std()))>1e-6:
            corr = float(np.corrcoef(a,b)[0,1])
    previous = map_coordinates(earlier,projected_xy,order=0,mode='constant',cval=0,prefilter=False)
    hits = len(previous[proposal&visible&(previous>0)])
    total = int(proposal.sum())
    overlaps = [{'mask_id':int(k),'noaa_ids':record.get(int(k),[]),'fraction':int(n)/total}
                for k,n in zip(*np.unique(previous[proposal&visible],return_counts=True),strict=True) if k>0]
    fraction = hits/total
    state = 'insufficient_geometry_or_motion'
    if corr is not None and corr>=.60:
        if fraction<=.10:
            state = 'structure_distinct_from_earlier_masks'
        elif fraction>=.50:
            state = 'likely_existing_mask_duplicate'
        else:
            state = 'partial_overlap_review'
    return {'state':state,'finite_coverage':usable,'signed_los_correlation':corr,
            'old_any_reference_coverage':fraction,'overlaps':overlaps}


def assess(intake, observations, identifiers, source, originals, new, acquired):
    noaa, image, early = new
    prior,error = acquired
    row = {'noaa':noaa,'current_time_utc':image['source_time'],'earlier_uri':early['uri'] if early else None,
           'proposal_sha256':image['proposal_sha256'],'training_approved':False}
    if not early:
        return {**row,'state':'no_earlier_training_image'}
    if not prior:
        return {**row,'state':'earlier_source_unavailable','reason':error}
    old_file, receipt = prior
    early_id = FILENAME.fullmatch(Path(early['uri']).name)[1]
    try:
        field,header,grid,old_time = checked_frame(old_file,receipt,datetime.strptime(early_id,'%Y%m%d_%H%M%S'))
    except (ValueError, OSError, KeyError) as exc:
        return {**row,'state':'earlier_source_invalid','reason':str(exc)}
    if abs((old_time-utc(early['time_utc'])).total_seconds())>60:
        raise ValueError('旧训练磁图时刻对照不符')
    stored = originals.get(early['uri'])
    if stored:
        registration = stored['registration']
    else:
        with Image.open(source.source(early['uri'])) as picture:
            original_gray = np.array(picture.convert('L'))
        registration = register(original_gray,field,grid)
    if not registration['accepted']:
        return {**row,'state':'earlier_alignment_unverified','registration':registration}
    _,current_header,_,current_time = load_observation(observations,image)
    elapsed = (old_time-current_time).total_seconds()
    if not -18*3600<=elapsed<=-6*3600:
        return {**row,'state':'earlier_time_outside_window','hours':elapsed/3600}
    proposal,box,physical = load_proposal(intake,image)
    x0,y0,x1,y1 = box
    yy,xx = np.mgrid[y0:y1,x0:x1]
    lat,lon,_ = inverse_disk(xx,yy,current_header,REGISTRATION)
    x,y,mu = projected_disk(lat,lon+carrington_drift(lat,elapsed),header,registration)
    visible = np.isfinite(x)&np.isfinite(y)&(mu>=.30)
    x,y = np.where(visible,x,-10000.),np.where(visible,y,-10000.)
    sampled = sample(field,grid,registration['orientation'],registration['adjustment_xy_scale'],x,y)
    reference = np.load(source.source(early['mask_uri']),allow_pickle=False)
    if reference.shape!=(1024,1024):
        raise ValueError('旧训练掩膜非原网格')
    stem = Path(early['uri']).stem
    items = {int(k):sorted(identifiers.get((stem,int(k)),set()))
             for k in early['mask_statistics']['pixels'] if int(k)>0}
    result = geometry(proposal,physical,reference,items,visible,np.stack((y,x)),sampled)
    return {**row,**result,'earlier_source_sha256':receipt['sha256'],'earlier_observed_utc':old_time.isoformat(),
            'hours':elapsed/3600,'registration':registration}


def run(dataset, intake, archives, physical, output):
    original = read(intake/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (original['state']!='completed' or original['test_accessed']
            or original['rows_sha256']!=digest(intake/'rows.json')
            or read(intake/'protocol.json')['dataset_sha256']!=manifest):
        raise ValueError('只允许封存的新增候选和旧训练图')
    source = SegmentationDataset(dataset,'AR','train')
    mapping = source.source('@ssafd/AR/MASK-NOAA.xlsx')
    identifiers = load_region_mapping(mapping)
    by_day = defaultdict(list)
    for row in source.rows:
        observed = FILENAME.fullmatch(Path(row['uri']).name)
        if observed and observed[1][9:]=='000000':
            by_day[observed[1][:8]].append(row)
    originals,receipts = allocate(physical)
    plan = {'intake_sha256':digest(intake/'summary.json'),'code_sha256':digest(__file__),'manifest_sha256':manifest,
            'old_noaa_map_sha256':digest(mapping),'old_physical_sources':receipts,'test_accessed':False}
    stamp_file = output/'protocol.json'
    if stamp_file.exists() and read(stamp_file)!=plan:
        raise ValueError('复核范围已变化')
    atomic_json(stamp_file,plan)
    selected = []
    for candidate in read(intake/'rows.json'):
        noon = [r for r in candidate['observations'] if r['hour']==12 and r['state']=='proposal_for_review']
        if len(noon)!=1:
            continue
        rows = by_day[noon[0]['source']['nominal_tai'][:8]]
        if len(rows)>1:
            raise ValueError('存在不能唯一定位的旧日期')
        selected.append((candidate['noaa'],noon[0],rows[0] if rows else None))
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = pool.map(lambda r:old_archive(r[2],originals['train'].get(r[2]['uri']) if r[2] else None,output),selected)
        results = []
        for i,(row,product) in enumerate(zip(selected,jobs,strict=True),1):
            results.append(assess(intake,archives,identifiers,source,originals['train'],row,product))
            atomic_json(output/'progress.json',{'state':'running','processed':i,'total':len(selected),'updated_utc':now()})
    atomic_json(output/'rows.json',results)
    summary = {'state':'completed','compared_observations':len(results),
               'counts':dict(Counter(r['state'] for r in results)),'rows_sha256':digest(output/'rows.json'),
               'scope':'Earlier reference overlap with magnetic stability. Distinct structures still have pending boundary review.',
               'approved_training_references':0,'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','intake','physical','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    parser.add_argument('--archives',type=Path,nargs='+',required=True)
    args = parser.parse_args()
    folder = output_path(args.output,args.dataset)
    args.output = folder
    with exclusive(folder/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(folder/'progress.json',{'state':'failed','reason':str(error),'updated_utc':now()})
            raise
