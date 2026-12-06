"""Collect new-number HMI candidates from the training era for independent labeling."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from threading import Lock

import numpy as np
from PIL import Image

from mdva.web.historical_hmi import download_hmi_hourly, source_url

from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import SIZE, sample
from .ar_published_shape import acquire, around, receipt_map
from .ar_srs_geometry_audit import load_coordinates
from .datasets import read_frozen
from .durable import atomic_json, commit
from .journal import read
from .runtime import digest, exclusive, now, output_path

REGISTRATION = {'orientation':[1,-1],'adjustment_xy_scale':[0.,0.,1.]}
SIDE = 64
HOURS = (12,18)
FITS_READ = Lock()


def select(dataset, blind, registry, cache, count, days_needed):
    rows = [r for r in read_frozen(dataset,'segmentation-ready.jsonl') if r['category']=='AR']
    split_dates = {r['date'] for r in rows if r['split']!='train'}
    split_dates.update(r['date_utc'] for r in blind['positive_review_rows']+blind['quiet_review_rows'])
    seen_numbers = {n for row in rows for n in row['noaa_ids']}
    all_dates = {r['date'] for r in rows}
    just_metadata = set()
    options = []
    for filename in sorted(registry):
        day = date.fromisoformat(filename[:8])
        days = [day+timedelta(days=offset) for offset in range(days_needed+1)]
        if (not date(2010,5,13)<=day<=days[-1]<=date(2020,12,31)
                or any(d.isoformat() in split_dates for d in days)):
            continue
        parsed,_,receipt = acquire(day,cache,registry)
        if not parsed or parsed['corrected_marker']:
            continue
        cases = [r for r in parsed['visible_regions'] if abs(r['longitude_west_deg'])<=68]
        for position in cases:
            # The selected interval is within NOAA cycle-24 numbering; do not extrapolate across rollovers.
            full = 10000+position['short_noaa']
            if full in seen_numbers:
                continue
            if sum(p['short_noaa']==position['short_noaa'] for p in parsed['visible_regions'])!=1:
                continue
            key = (day.isoformat() in all_dates,position['section']!='IA',
                   abs(47-abs(position['longitude_west_deg'])),day,full)
            options.append((key,{'date':day.isoformat(),'noaa':full,'source_sha256':receipt['sha256'],
                                 'date_already_in_original_train':day.isoformat() in all_dates,'position':position}))
            just_metadata.add(full)
    picked,used_days,used_ids = [],set(),set()
    for _,row in sorted(options,key=lambda x:x[0]):
        if row['date'] in used_days or row['noaa'] in used_ids:
            continue
        used_days.add(row['date'])
        used_ids.add(row['noaa'])
        picked.append(row)
        if len(picked)>=count:
            break
    if not picked:
        raise ValueError('没有日期及NOAA独立的候选训练编号')
    return picked,{'new_candidate_number_count':len(just_metadata),'eligible_records':len(options)}


def raw_frame(stamp,folder,prior):
    nominal = stamp.strftime('%Y%m%d_%H%M%S')
    receipt = folder/(nominal+'.json')
    meta = read(receipt)
    source_folder = folder
    if meta is None and prior is not None:
        meta = read(prior/'observations'/folder.name/receipt.name)
        if meta is not None:
            source_folder = prior/'observations'/folder.name
    if not meta:
        raw,meta = download_hmi_hourly(nominal)
        path = folder/meta['filename']
        commit(path,lambda stream:stream.write(raw))
        meta.update(sha256=digest(path),downloaded_utc=now())
        atomic_json(receipt,meta)
    expected,leaf = source_url(nominal)
    if (meta['url'],meta['filename'])!=(expected,leaf):
        raise ValueError('历史磁场来源变化')
    with FITS_READ:
        checked = checked_frame(source_folder/leaf,meta,stamp)
    return checked,meta


def mask_crop(gray, shape, filename):
    bounds,region = shape
    local = gray[bounds]
    image = np.stack([local]*3,axis=-1)
    marked = image.copy()
    marked[region] = ((.55*image[region]+.45*np.array([27,220,226])).round()).astype(np.uint8)
    result = Image.fromarray(np.concatenate((image,marked),axis=1))
    result = result.resize((result.width*4,result.height*4),Image.Resampling.NEAREST)
    commit(filename,lambda stream:result.save(stream,format='PNG'))


def render(field):
    data = np.clip(np.nan_to_num(field,nan=0.),-1200.,1200.)
    scaled = np.arcsinh(data/40.)/np.arcsinh(30.)
    result = np.rint(127.5*(1+scaled)).astype(np.uint8)
    result[~np.isfinite(field)]=255
    return result


def inspect(row,out,registry,test_times,prior,hours):
    day = date.fromisoformat(row['date'])
    folder = out/'observations'/row['date']
    folder.mkdir(parents=True,exist_ok=True)
    published,raw,source = acquire(day,out/'srs',registry)
    if not published or source['sha256']!=row['source_sha256']:
        raise ValueError('NOAA 下载来源变化')
    panels,observations = [],[]
    yy,xx = np.mgrid[:SIZE,:SIZE]
    for hour in hours:
        stamp = datetime.combine(day,time(0))+timedelta(hours=hour)
        try:
            (original,header,grid,observed),provenance = raw_frame(stamp,folder,prior)
        except (OSError,ValueError) as error:
            observations.append({'hour':hour,'state':'unavailable','reason':str(error)})
            continue
        if observed.isoformat() in test_times:
            raise ValueError('候选与已有观测精确重合')
        coords = load_coordinates(raw,published,observed,header,REGISTRATION).get(row['noaa']%10000)
        if coords is None:
            observations.append({'hour':hour,'state':'no_verified_position','source':provenance})
            continue
        physical = sample(original,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],xx,yy)
        shape = around(physical,coords,SIDE)
        if shape is None:
            observations.append({'hour':hour,'state':'no_bounded_magnetic_structure','source':provenance,
                                 'source_time':observed.isoformat()})
            continue
        gray = render(physical)
        preview = folder/f'{hour:02d}.png'
        mask_crop(gray,shape,preview)
        (y,x),local = shape
        stats = np.abs(physical[y,x][local])
        measurements = {'area':int(local.sum()),'absolute_field_p95_gauss':float(np.percentile(stats,95)),
                        'positive_fraction':float(np.mean(physical[y,x][local]>=50)),
                        'negative_fraction':float(np.mean(physical[y,x][local]<=-50))}
        width = y.stop-y.start,x.stop-x.start
        if width!=(SIDE,SIDE):
            raise ValueError('搜索框超出目标网格')
        aligned_view = physical[y,x].copy()
        panels.append(aligned_view)
        product = folder/f'{hour:02d}-proposal.npz'
        commit(product,lambda stream:np.savez_compressed(stream,field=aligned_view,proposal=local,
                                    bbox_xyxy=[x.start,y.start,x.stop,y.stop]))
        observations.append({'hour':hour,'state':'proposal_for_review','source':provenance,
            'source_time':observed.isoformat(),'center_xy':list(coords),'measurements':measurements,
            'preview':preview.relative_to(out).as_posix(),'preview_sha256':digest(preview),
            'proposal':product.relative_to(out).as_posix(),'proposal_sha256':digest(product)})
    score = None
    if len(panels)==2:
        a,b = panels
        overlap = np.isfinite(a)&np.isfinite(b)
        if overlap.sum()>=64 and min(a[overlap].std(),b[overlap].std())>1e-6:
            score = float(np.corrcoef(np.clip(a[overlap],-300,300),np.clip(b[overlap],-300,300))[0,1])
    return {**row,'observations':observations,'status':'awaiting_boundary_review' if panels else 'no_proposal',
            'same_instrument_crop_correlation':score,'training_approved':False}


def gallery(rows,out):
    sections = []
    for case in rows:
        images = ''.join(f'<figure><figcaption>{escape(row["source_time"])}</figcaption>'
            f'<img src="{escape(row["preview"])}" alt="左侧原始磁场显示，右侧候选范围"></figure>'
            for row in case['observations'] if row['state']=='proposal_for_review')
        sections.append(f'<article><h2>{case["date"]} · NOAA {case["noaa"]}</h2>'
                        f'<p>{len([r for r in case["observations"] if r["state"]=="proposal_for_review"])} 幅核验磁图待审。</p>'
                        f'<div>{images}</div></article>')
    html = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>AR 新编号训练候选</title>'
            '<style>body{font:16px/1.6 system-ui;max-width:1100px;margin:30px auto;padding:0 16px;background:#101828;color:#e4edf7}'
            'article{margin:20px 0;background:#1b293d;border-radius:8px;padding:16px}article div{display:flex;flex-wrap:wrap;gap:12px}'
            'figure{margin:0;max-width:100%}img{width:420px;max-width:100%;height:auto;display:block}h2{font-size:19px}</style>'
            '<h1>AR 新编号训练候选</h1><p>同一张局部磁图左侧为带物理单位的观测所生成的灰度预览，右侧为自动圈定的待审范围。'
            'NOAA 通报提供位置线索，候选边界须独立审核后才能用于训练。</p>' + ''.join(sections))
    path = out/'新增训练候选.html'
    commit(path,lambda stream:stream.write(html.encode('utf-8')))
    return digest(path)


def run(dataset,blind,srs_roots,output,count,raw_cache=None,hours=HOURS):
    if count<1 or count>48:
        raise ValueError('单次新增训练样本核验限1–48个编号')
    if len(hours)!=2 or sorted(set(hours))!=list(hours) or not 1<=hours[0]<hours[1]<=36:
        raise ValueError('需要通报对应日期开始后36小时内的两个递增整点')
    blind_plan = read(blind)
    if not blind_plan['candidate_only'] or blind_plan['detector_output_present']:
        raise ValueError('盲测清单需处于隔离状态')
    registry = receipt_map(srs_roots)
    cache = output/'srs'
    cache.mkdir(parents=True,exist_ok=True)
    selected,stats = select(dataset,blind_plan,registry,cache,count,hours[-1]//24)
    plan = {'code_sha256':digest(__file__),'blind_metadata_sha256':digest(blind),
            'dataset_sha256':digest(dataset/'manifest-hashes.json'),'selected':selected,'eligible_metadata':stats,
            'reused_archive_protocol_sha256':digest(raw_cache/'protocol.json') if raw_cache else None,
            'nominal_hours':list(hours),'reference_ready':False,'test_accessed':False}
    file = output/'protocol.json'
    if file.exists() and read(file)!=plan:
        raise ValueError('新来源名单发生变化，使用新编号')
    atomic_json(file,plan)
    fingerprints = {r['time_utc'] for r in read_frozen(dataset,'segmentation-ready.jsonl') if r['category']=='AR'}
    entries = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i,item in enumerate(pool.map(lambda r:inspect(r,output,registry,fingerprints,raw_cache,hours),selected),1):
            entries.append(item)
            atomic_json(output/'progress.json',{'state':'running','processed':i,'planned':len(selected),'updated_utc':now()})
    atomic_json(output/'rows.json',entries)
    both = [r for r in entries if r['same_instrument_crop_correlation'] is not None]
    out = {'state':'completed','numbered_candidates':len(entries),'candidate_states':dict(Counter(r['status'] for r in entries)),
           'frames':sum(len(c['observations']) for c in entries),
           'observation_states':dict(Counter(r['state'] for c in entries for r in c['observations'])),
           'dates_new_to_original_dataset':sum(not row['date_already_in_original_train'] for row in entries),
           'both_comparable':len(both),'both_correlated_above_060':sum(r['same_instrument_crop_correlation']>=.6 for r in both),
           'approved_training_references':0,'rows_sha256':digest(output/'rows.json'),
           'protocol_sha256':digest(file),'gallery_sha256':gallery(entries,output),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',out)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return out


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','blind','output'):
        p.add_argument('--'+key,type=Path,required=True)
    p.add_argument('--srs-roots',type=Path,nargs='+',required=True)
    p.add_argument('--count',type=int,default=24)
    p.add_argument('--raw-cache',type=Path)
    p.add_argument('--hours',nargs=2,type=int,default=HOURS)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
