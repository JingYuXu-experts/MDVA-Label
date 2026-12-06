"""Find compact weak magnetic cores repeated in two high-quality hourly samples."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date,datetime,time
import json
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter,label,map_coordinates

from .ar_fresh_weak_campaign import REGISTRATION,SIZE,write_frame
from .ar_hmi_candidate_neighbors import carrington_drift,inverse_disk,projected_disk
from .ar_hmi_registration import DISPLAY_RADIUS,sample
from .ar_new_reference_intake import raw_frame
from .ar_reference_review_packet import PAGE,SCHEMA
from .ar_srs_geometry_audit import load_coordinates
from .durable import atomic_json,commit
from .forecast_srs_availability import parse_srs
from .journal import read
from .runtime import digest,exclusive,now,output_path

SIDE=56
LOW=50.
HIGH=200.
MIN_AREA=24
MAX_AREA=255


def compact_core(field,where):
    """Find one locally distinct core near the SRS point, without reconstructing an outline."""
    x,y=(int(round(v)) for v in where)
    top,left=y-SIDE//2,x-SIDE//2
    crop=field[top:top+SIDE,left:left+SIDE]
    if crop.shape!=(SIDE,SIDE):
        return None
    yy,xx=np.ogrid[:SIDE,:SIDE]
    r=np.hypot(xx+left-where[0],yy+top-where[1])
    valid=np.isfinite(crop)
    annulus=crop[valid&(r>=21)&(r<=27)]
    if len(annulus)<40:
        return None
    center=float(np.median(annulus))
    noise=float(1.4826*np.median(np.abs(annulus-center)))
    threshold=max(LOW,3*noise)
    score=gaussian_filter(np.where(valid,crop-center,0.).astype(np.float32),.8)
    choices=[]
    for sign in (-1,1):
        labels,count=label(valid&(r<=22)&(sign*score>=threshold))
        for k in range(1,count+1):
            cut=labels==k
            size=int(cut.sum())
            if not MIN_AREA<=size<=MAX_AREA or r[cut].min()>14:
                continue
            absolute=float(np.percentile(np.abs(crop[cut]),95))
            if absolute<=HIGH:
                choices.append((float(r[cut].min()),-size,sign,cut,absolute))
    if not choices:
        return None
    _,neg,sign,cut,p95=min(choices,key=lambda c:c[:3])
    return {'offset':[left,top],'cut':cut,'area':-neg,'field_p95':p95,'sign':sign,'threshold':threshold}


def pair_core(prior,current,a,b,delta):
    h1,f1=prior
    h2,f2=current
    x0,y0=b['offset']
    yi,xi=np.mgrid[:SIDE,:SIDE]
    yy,xx=yi+y0,xi+x0
    lat,lon,mu=inverse_disk(xx,yy,h2,REGISTRATION)
    x,y,visible=projected_disk(lat,lon+carrington_drift(lat,-delta),h1,REGISTRATION)
    valid=(mu>0)&(visible>0)&np.isfinite(x)&np.isfinite(y)
    x,y=np.where(valid,x,-2.),np.where(valid,y,-2.)
    offx,offy=a['offset']
    old=map_coordinates(a['cut'].astype(np.uint8),(y-offy,x-offx),order=0,mode='constant',cval=0)>0
    new=b['cut']
    hits=int((old&new).sum())
    overlap=hits/max(1,int((old|new).sum()))
    before=map_coordinates(f1,(y,x),order=1,mode='constant',cval=np.nan)
    paired=new&valid&np.isfinite(before)
    area=int(paired.sum())
    correlation=None
    if area>=MIN_AREA and area>=.90*int(new.sum()):
        v,w=before[paired],f2[yy,xx][paired]
        if min(v.std(),w.std())>1e-6:
            correlation=float(np.corrcoef(v,w)[0,1])
    accepted=(hits>=16 and overlap>=.35 and correlation is not None and correlation>=.60 and a['sign']==b['sign'])
    return {'projected_iou':overlap,'overlap_pixels':hits,'signed_correlation':correlation,'paired_pixels':area,
            'same_sign':a['sign']==b['sign'],'passes_screen':bool(accepted)}


def acquire(case,previous,output):
    day=date.fromisoformat(case['day'])
    first=previous/'fits'/case['day']
    second=output/'fits'/case['day']
    second.mkdir(parents=True,exist_ok=True)
    srs=previous/'srs'/day.strftime('%Y%m%dSRS.txt')
    if digest(srs)!=case['bulletin_sha256']:
        raise ValueError('现场通报指纹不同')
    raw=srs.read_bytes()
    bulletin=parse_srs(raw,day,retain_beyond_limb=True)
    yy,xx=np.mgrid[:SIZE,:SIZE]
    contexts=[]
    for hour in (12,13):
        when=datetime.combine(day,time(hour))
        if hour==12 and not (first/(when.strftime('%Y%m%d_%H%M%S')+'.json')).is_file():
            return {'short_noaa':case['short_noaa'],'day':case['day'],'state':'missing_high_quality_hour',
                    'failed_hour':hour,'reason':'首轮没有归档时刻收据','frames':[]}
        try:
            (field,header,grid,stamp),source=raw_frame(when,first if hour==12 else second,None)
        except (ValueError,OSError,KeyError) as error:
            return {'short_noaa':case['short_noaa'],'day':case['day'],'state':'missing_high_quality_hour',
                    'failed_hour':hour,'reason':str(error),'frames':[]}
        location=load_coordinates(raw,bulletin,stamp,header,REGISTRATION).get(case['short_noaa'])
        if location is None:
            return {'short_noaa':case['short_noaa'],'day':case['day'],'state':'unverified_geometry','frames':[]}
        field=sample(field,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],xx,yy)
        core=compact_core(field,location)
        contexts.append((header,field,stamp,source,location,core))
    quality=[]
    for _,_,_,source,_,core in contexts:
        quality.append({'source_sha256':source['sha256'],'core':{k:v for k,v in core.items() if k!='cut'} if core else None})
    if any(x[-1] is None for x in contexts):
        return {'short_noaa':case['short_noaa'],'day':case['day'],'state':'no_matched_compact_weak_core',
                'measurements':quality,'frames':[]}
    prior,current=contexts
    elapsed=(current[2]-prior[2]).total_seconds()
    if not 3500<=elapsed<=3700:
        raise ValueError('需要两帧相差一小时的实测资料')
    matched=pair_core(prior[:2],current[:2],prior[-1],current[-1],elapsed)
    result={'short_noaa':case['short_noaa'],'day':case['day'],'measurements':quality,'pair':matched,'frames':[],
            'state':'stable_compact_core' if matched['passes_screen'] else 'core_not_confirmed_across_hours'}
    if matched['passes_screen']:
        for _,field,stamp,source,location,core in contexts:
            radius=float(np.hypot(location[0]-511.5,location[1]-511.5)/DISPLAY_RADIUS)
            stats={'area':core['area'],'absolute_field_p95_gauss':core['field_p95'],
                   'projected_radius':radius,'weak':True,'small':True,'limb':radius>=.90,
                   'area_kind':'compact_magnetic_core_only'}
            frame=write_frame(output,case,stamp,field,source,location,stats)
            result['frames'].append({**frame,'later_reference_state':'independent_hourly_observation_support',
                                     'temporal_signed_correlation':matched['signed_correlation']})
    return result


def run(dataset,previous,output):
    source=read(previous/'summary.json')
    protocol=read(previous/'protocol.json')
    if (any(r['test_accessed'] for r in (source,protocol))
            or protocol['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or source['rows_sha256']!=digest(previous/'rows.json')
            or source['catalog_sha256']!=digest(previous/'catalog.json')):
        raise ValueError('需要已归档的2026日期采集')
    cv2.setNumThreads(1)
    plan={'code_sha256':digest(__file__),'source_sha256':digest(previous/'summary.json'),
          'capture_hours':[12,13],'range':[MIN_AREA,MAX_AREA],'field_p95_limit_gauss':HIGH,
          'minimum_local_field_gauss':LOW,'min_projected_iou':.35,'min_correlation':.60,
          'page_sha256':digest(PAGE),'test_accessed':False}
    file=output/'protocol.json'
    if file.is_file() and read(file)!=plan:
        raise ValueError('紧凑磁核核验规则不同')
    atomic_json(file,plan)
    rows=[]
    subjects=protocol['selected']
    with ThreadPoolExecutor(max_workers=3) as pool:
        for i,row in enumerate(pool.map(lambda r:acquire(r,previous,output),subjects),1):
            rows.append(row)
            atomic_json(output/'progress.json',{'state':'collecting','processed':i,'total':len(subjects),'updated_utc':now()})
    frames=[f for r in rows for f in r['frames']]
    atomic_json(output/'rows.json',rows)
    book={'schema':SCHEMA,'protocol_sha256':digest(file),'role':'training_reference_review','frames':frames,'test_accessed':False}
    catalog=output/'catalog.json'
    atomic_json(catalog,book)
    receipt=digest(catalog)
    page=output/'活动区边界复核.html'
    if frames:
        html=PAGE.read_text(encoding='utf-8').replace('/* CATALOG */',
            json.dumps({**book,'catalog_sha256':receipt},ensure_ascii=False).replace('<','\\u003c'),1)
        commit(page,lambda o:o.write(html.encode('utf-8')))
    report={'state':'awaiting_independent_review','frames':len(frames),'groups':len({r['noaa'] for r in frames}),
            'priority_frames':len(frames),'limb_frames':sum(r['measurements']['limb'] for r in frames),
            'counts':dict(Counter(r['state'] for r in rows)),'approved_training_references':0,'catalog_sha256':receipt,
            'html_sha256':digest(page) if frames else None,'rows_sha256':digest(output/'rows.json'),
            'scope':'Compact core area describes the measured location cue. It is not a boundary of the entire activity region.',
            'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','processed':len(rows),'total':len(subjects),'updated_utc':now()})
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','previous','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
