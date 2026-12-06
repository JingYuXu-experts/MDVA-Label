"""Register independent training candidate observations on the same photosphere coordinates."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np
from scipy.ndimage import map_coordinates

from .ar_hmi_candidate_neighbors import carrington_drift, checked_frame, inverse_disk, projected_disk
from .ar_hmi_registration import sample
from .ar_new_reference_intake import REGISTRATION
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def load_observation(archive_roots, source):
    meta = source['source']
    date_stamp = datetime.strptime(meta['nominal_tai'],'%Y%m%d_%H%M%S')
    filename = meta['filename']
    for root in archive_roots:
        for path in root.joinpath('observations').glob('*/'+filename):
            if digest(path)!=meta['sha256']:
                raise ValueError('历史磁图指纹不同')
            return checked_frame(path,meta,date_stamp)
    raise ValueError('找不到归档磁图')


def load_proposal(intake, receipt):
    file = intake/receipt['proposal']
    if digest(file)!=receipt['proposal_sha256']:
        raise ValueError('候选范围身份不同')
    with np.load(file,allow_pickle=False) as record:
        return record['proposal'],record['bbox_xyxy'],record['field']


def compare(intake, archives, a, b):
    mask_a,box_a,field_a = load_proposal(intake,a)
    mask_b,box_b,_ = load_proposal(intake,b)
    _,header_a,_,time_a = load_observation(archives,a)
    field_b,header_b,grid_b,time_b = load_observation(archives,b)
    elapsed = (time_b-time_a).total_seconds()
    if elapsed<3600:
        raise ValueError('训练候选需要互相独立的观测时间')
    x0,y0,x1,y1 = box_a
    yy,xx = np.mgrid[y0:y1,x0:x1]
    lat,lon,_ = inverse_disk(xx,yy,header_a,REGISTRATION)
    bx,by,mu = projected_disk(lat,lon+carrington_drift(lat,elapsed),header_b,REGISTRATION)
    visible = np.isfinite(bx)&np.isfinite(by)&(mu>=.25)
    clean_x,clean_y = np.where(visible,bx,-10000.),np.where(visible,by,-10000.)
    later = sample(field_b,grid_b,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],clean_x,clean_y)
    other = map_coordinates(mask_b.astype(np.uint8),np.stack([clean_y-box_b[1],clean_x-box_b[0]]),
                           order=0,mode='constant',cval=0,prefilter=False)>0
    common = int(np.count_nonzero(mask_a&other))
    overlap = common/np.count_nonzero(mask_a|other)
    selected = visible&mask_a&np.isfinite(field_a)&np.isfinite(later)
    measured = int(selected.sum())
    coverage = measured/max(1,int(mask_a.sum()))
    corr = None
    if measured>=64 and coverage>=.90:
        v,w = np.clip(field_a[selected],-300,300),np.clip(later[selected],-300,300)
        if min(float(v.std()),float(w.std()))>1e-6:
            corr = float(np.corrcoef(v,w)[0,1])
    return {'elapsed_hours':elapsed/3600,'selected_pixels':measured,'selected_pixel_coverage':coverage,
            'signed_los_correlation':corr,'projected_proposal_iou':overlap,
            'state':'comparable_support' if corr is not None and corr>=.60 and overlap>=.20 else 'manual_check'}


def run(intake, archives, output):
    old = read(intake/'summary.json')
    if old['test_accessed'] or old['state']!='completed' or old['rows_sha256']!=digest(intake/'rows.json'):
        raise ValueError('新增候选资料未完成或身份不符')
    rows = []
    for row in read(intake/'rows.json'):
        observations = [r for r in row['observations'] if r['state']=='proposal_for_review']
        result = compare(intake,archives,*observations) if len(observations)==2 else {'state':'single_or_missing'}
        rows.append({'date':row['date'],'noaa':row['noaa'],**result,'training_approved':False})
    atomic_json(output/'rows.json',rows)
    completed = {'state':'completed','intake_sha256':digest(intake/'summary.json'),
                 'counts':dict(Counter(r['state'] for r in rows)),
                 'both_measurable':sum(r.get('signed_los_correlation') is not None for r in rows),
                 'approved_training_references':0,'rows_sha256':digest(output/'rows.json'),
                 'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',completed)
    return completed


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','intake','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--archives',type=Path,nargs='+',required=True)
    args = parser.parse_args()
    print(run(args.intake,args.archives,output_path(args.output,args.dataset)),flush=True)
