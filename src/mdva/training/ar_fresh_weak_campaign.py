"""Collect new, dated HMI observations for independent review of small and weak ARs."""
import argparse
from collections import Counter,defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date,datetime,time,timedelta,timezone
import json
from pathlib import Path
import re

import cv2
import numpy as np
from PIL import Image

from .ar_hmi_candidate_neighbors import panel
from .ar_hmi_registration import DISPLAY_RADIUS,SIZE,sample
from .ar_new_reference_intake import REGISTRATION,raw_frame,render
from .ar_published_shape import around
from .ar_reference_review_packet import PAGE,SCHEMA
from .ar_srs_geometry_audit import load_coordinates
from .datasets import read_frozen
from .durable import atomic_json,commit
from .forecast_srs_availability import fetch,parse_srs
from .journal import read
from .runtime import digest,exclusive,now,output_path


SPOT_AREA=re.compile(r'^\s*(\d{4})\s+[NS]\d{2}[EW]\d{2}\s+\d{1,3}\s+(\d{1,4})\s+[A-Za-z]{3}\s',re.M)
START=date(2026,3,1)
END=date(2026,5,15)


def archive_ids(folders,protected):
    numbers=set()
    days=set()
    for folder in folders:
        # Read SRS text only. The protected HMI and annotation directories are never opened.
        for path in folder.glob('*SRS.txt'):
            day=datetime.strptime(path.name[:8],'%Y%m%d').date()
            if day not in protected:
                continue
            receipt=read(path.with_suffix('.source.json'),{})
            if digest(path)!=receipt.get('sha256'):
                raise ValueError('冻结盲测通报缓存指纹变化')
            raw=path.read_bytes()
            report=parse_srs(raw,day,retain_beyond_limb=True)
            numbers.update(x['short_noaa'] for x in report['visible_regions'])
            days.add(day)
    return numbers,days


def srs_record(day,cache):
    try:
        report,sha=fetch(day,cache,retain_beyond_limb=True)
        raw=(cache/day.strftime('%Y%m%dSRS.txt')).read_bytes()
        if report['corrected_marker']:
            return {'state':'corrected_bulletin','sha256':sha}
        return {'state':'available','report':report,'sha256':sha,'raw':raw}
    except (ValueError,OSError) as exc:
        return {'state':'unavailable','reason':str(exc)}


def select(records,excluded,protected,limit):
    grouped=defaultdict(list)
    for day,r in records.items():
        if r['state']!='available' or day in protected:
            continue
        areas={int(n):int(a) for n,a in SPOT_AREA.findall(r['raw'].decode('ascii'))}
        positions=r['report']['visible_regions']
        count=Counter(x['short_noaa'] for x in positions)
        for p in positions:
            region=p['short_noaa']
            longitude=abs(p['longitude_west_deg'])
            area=areas.get(region)
            if (count[region]!=1 or region in excluded or not 12<=longitude<=69
                    or (p['section']!='IA' and (area is None or area>50))):
                continue
            # NOAA size describes the spots. Magnetic extent and strength are measured only after acquisition.
            rank=(abs(58-longitude),p['section']!='IA',area or 0,day,region)
            grouped[region].append((rank,day,p,area))
    selected=[]
    used_days=set()
    for n,choices in sorted(grouped.items(),key=lambda item:min(x[0] for x in item[1])):
        outside=[x for x in sorted(choices) if x[1] not in used_days]
        if not outside:
            continue
        _,day,p,area=outside[0]
        selected.append({'short_noaa':n,'day':day.isoformat(),'position':p,'reported_spot_area':area,
                         'bulletin_sha256':records[day]['sha256'],'hours':[12,18]})
        used_days.add(day)
        if len(selected)>=limit:
            break
    return selected,len(grouped)


def magnetic_candidate(field,center):
    shape=around(field,center,64)
    if shape is None:
        return None
    window,mask=shape
    core=np.abs(field[window][mask])
    if len(core)<32 or not np.isfinite(core).all():
        return None
    p95=float(np.percentile(core,95))
    if p95<50:
        return None
    x,y=center
    radius=float(np.hypot(x-511.5,y-511.5)/DISPLAY_RADIUS)
    return {'area':len(core),'absolute_field_p95_gauss':p95,'projected_radius':radius,
            'weak':p95<=200,'small':len(core)<256,'limb':radius>=.90}


def write_frame(root,case,obs,field,source,center,stats):
    noaa=10000+case['short_noaa']
    stamp=obs.astimezone(timezone.utc)
    sid=f"AR{noaa}-{stamp:%Y%m%dT%H%M%SZ}"
    assets={}
    items=(('magnetogram',Image.fromarray(render(field))),('signed',panel(field)),
           ('valid',Image.fromarray((np.isfinite(field)*255).astype(np.uint8))))
    for name,picture in items:
        target=root/'observations'/sid/f'{name}.png'
        commit(target,lambda stream:picture.save(stream,format='PNG'))
        assets[name]={'path':target.relative_to(root).as_posix(),'sha256':digest(target)}
    return {'id':sid,'noaa':noaa,'short_noaa':case['short_noaa'],'utc':stamp.isoformat(),'assets':assets,
            'image_shape':[SIZE,SIZE],'center_xy':list(center),'source':source,'observation_group':case['day'],
            'notice_sha256':case['bulletin_sha256'],'reported_spot_area':case['reported_spot_area'],
            'measurements':stats,'focus':stats['weak'] and (stats['small'] or stats['limb']),
            'sharp_state':'identity_not_independently_confirmed','earlier_reference_state':'outside_original_archive',
            'training_approved':False}


def acquire(case,records,dates,root):
    day=date.fromisoformat(case['day'])
    folder=root/'fits'/case['day']
    folder.mkdir(parents=True,exist_ok=True)
    yy,xx=np.mgrid[:SIZE,:SIZE]
    record=records[day]
    frames=[]
    notes=[]
    for hour in case['hours']:
        stamp=datetime.combine(day,time(hour))
        try:
            (raw,header,grid,obs),meta=raw_frame(stamp,folder,None)
        except (OSError,ValueError,KeyError) as exc:
            notes.append({'hour':hour,'state':'source_invalid_or_unavailable','reason':str(exc)})
            continue
        if obs.astimezone(timezone.utc).date() in dates:
            raise ValueError('下载帧与已经划分的日期相重叠')
        points=load_coordinates(record['raw'],record['report'],obs,header,REGISTRATION)
        where=points.get(case['short_noaa'])
        if where is None:
            notes.append({'hour':hour,'state':'no_verified_on_disk_projection'})
            continue
        nearest=min((np.hypot(where[0]-x,where[1]-y) for k,(x,y) in points.items()
                     if k!=case['short_noaa']),default=1024.)
        if nearest<22:
            notes.append({'hour':hour,'state':'neighbor_too_close_for_isolated_screen','pixel_distance':float(nearest)})
            continue
        field=sample(raw,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],xx,yy)
        stats=magnetic_candidate(field,where)
        if stats is None:
            notes.append({'hour':hour,'state':'no_bounded_measured_structure'})
            continue
        frame=write_frame(root,case,obs,field,meta,where,stats)
        notes.append({'hour':hour,'state':'requires_independent_boundary','id':frame['id']})
        frames.append(frame)
    return {**case,'observations':notes,'frames':frames}


def run(dataset,blind,notice_roots,output,limit):
    if not 4<=limit<=40:
        raise ValueError('本批采集限4至40个分离通报编号')
    cv2.setNumThreads(1)
    inventory=[r for r in read_frozen(dataset,'segmentation-ready.jsonl') if r['category']=='AR']
    frozen=read(blind)
    held={date.fromisoformat(r['date_utc']) for name in ('positive_review_rows','quiet_review_rows') for r in frozen[name]}
    notice_days=held|{d+timedelta(days=1) for d in held}|{d-timedelta(days=1) for d in held}
    found,cached_days=archive_ids(notice_roots,notice_days)
    protected=held|{date.fromisoformat(r['date']) for r in inventory}
    if START-max(protected)<timedelta(days=45):
        raise ValueError('本轮固定历史观测窗口与独立评估日期距离不足')
    known={int(n)%10000 for r in inventory for n in r['noaa_ids'] if type(n) is int and n>0}
    dates=[START+timedelta(days=n) for n in range((END-START).days+1)]
    cache=output/'srs'
    cache.mkdir(parents=True,exist_ok=True)
    with ThreadPoolExecutor(max_workers=5) as pool:
        records=dict(zip(dates,pool.map(lambda d:srs_record(d,cache),dates),strict=True))
    available={str(d):{k:v for k,v in record.items() if k not in ('raw','report')} for d,record in records.items()}
    selected,possible=select(records,known|found,protected,limit)
    if not selected:
        raise ValueError('目标窗口无符合条件的候选通报')
    plan={'code_sha256':digest(__file__),'page_sha256':digest(PAGE),'manifest_sha256':digest(dataset/'manifest-hashes.json'),
          'protected_metadata_sha256':digest(blind),'date_range':[str(START),str(END)],'limit':limit,
          'legacy_and_held_short_ids_excluded':len(known|found),'held_cached_reports_screened':len(cached_days),
          'held_current_report_days_screened':len(held&cached_days),'last_protected_date':str(max(protected)),
          'possible_short_ids':possible,'bulletins':available,'selected':selected,'test_accessed':False}
    plan_path=output/'protocol.json'
    if plan_path.exists() and read(plan_path)!=plan:
        raise ValueError('采集范围、通报版本或筛查规则发生变化')
    atomic_json(plan_path,plan)
    rows=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for i,row in enumerate(pool.map(lambda p:acquire(p,records,protected,output),selected),1):
            rows.append(row)
            atomic_json(output/'progress.json',{'state':'collecting','processed':i,'total':len(selected),'updated_utc':now()})
    frames=[f for row in rows for f in row['frames']]
    if len({r['source']['sha256'] for r in frames})!=len(frames):
        raise ValueError('收录原始磁图存在重复')
    frames.sort(key=lambda r:(not r['focus'],r['noaa'],r['utc']))
    atomic_json(output/'rows.json',rows)
    book={'schema':SCHEMA,'protocol_sha256':digest(plan_path),'frames':frames,'test_accessed':False,
          'role':'training_reference_review'}
    index=output/'catalog.json'
    atomic_json(index,book)
    stamp=digest(index)
    page=output/'活动区边界复核.html'
    if frames:
        html=PAGE.read_text(encoding='utf-8').replace('/* CATALOG */',
                    json.dumps({**book,'catalog_sha256':stamp},ensure_ascii=False).replace('<','\\u003c'),1)
        commit(page,lambda f:f.write(html.encode('utf-8')))
    counts=Counter(x['state'] for r in rows for x in r['observations'])
    result={'state':'awaiting_independent_review','frames':len(frames),'groups':len({r['noaa'] for r in frames}),
            'priority_frames':sum(r['focus'] for r in frames),'weak_frames':sum(f['measurements']['weak'] for f in frames),
            'weak_small_frames':sum(f['measurements']['weak'] and f['measurements']['small'] for f in frames),
            'weak_limb_frames':sum(f['measurements']['weak'] and f['measurements']['limb'] for f in frames),
            'bulletin_count':sum(r['state']=='available' for r in records.values()),'proposed_short_ids':len(selected),
            'frame_states':dict(counts),'approved_training_references':0,'catalog_sha256':stamp,
            'html_sha256':digest(page) if frames else None,'rows_sha256':digest(output/'rows.json'),'test_accessed':False,
            'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','processed':len(rows),'total':len(rows),'updated_utc':now()})
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','blind','output'):
        p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--notice-roots',nargs='+',type=Path,required=True)
    p.add_argument('--limit',type=int,default=32)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
