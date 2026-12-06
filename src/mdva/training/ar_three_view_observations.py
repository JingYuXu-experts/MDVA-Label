"""Review the frozen AR additions and matched controls against nearby observations."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from statistics import median

import numpy as np
from PIL import Image

from .ar_continuum_geometry import inspect_pair, read_native
from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import checked_frame, evaluate, neighbor, reports
from .ar_hmi_registration import FILENAME, SIZE
from .datasets import SegmentationDataset, read_frozen
from .durable import atomic_json, commit
from .forecast_srs_availability import lookup_day
from .journal import read
from .runtime import digest, exclusive, now, output_path


CONTROL, UNMATCHED = 'matches_development_reference', 'awaiting_independent_observation'
CORRELATION_SCREEN = .60


def correlation(row, hour):
    return row.get('neighbors',{}).get(str(hour),{}).get('candidate_box',{}).get('signed_correlation')


def temporal_stats(rows,hours):
    bilateral = [(a,b) for r in rows if (a:=correlation(r,-hours)) is not None and (b:=correlation(r,hours)) is not None]
    result = {'cases':len(rows),'continuum_states':dict(Counter(r['continuum']['state'] for r in rows)),
              'bilateral_measured':len(bilateral),
              'bilateral_magnetic_screen':sum(min(a,b)>=CORRELATION_SCREEN for a,b in bilateral),
              'with_nearby_srs_prior':sum(bool(r.get('srs',{}).get('prior',{}).get('nearby_positions')) for r in rows),
              'with_nearby_srs_either':sum(any(v.get('nearby_positions') for v in r.get('srs',{}).values()) for r in rows)}
    for hour in (-hours,hours):
        values = [value for row in rows if (value:=correlation(row,hour)) is not None]
        result[str(hour)] = {'measured':len(values),'median_signed_correlation':median(values) if values else None}
    return result


def gallery(rows,hours):
    fragments = ['<!doctype html><html lang="zh-CN"><meta charset="UTF-8"><title>AR 新增候选观测复核</title>',
                 '<style>body{font:16px system-ui;margin:2rem;color:#eef4fa;background:#151d27}article{background:#273646;padding:1rem;margin:1rem 0}img{display:block;max-width:100%;height:auto;margin:.6rem 0}</style>',
                 f'<h1>AR 新增候选观测复核</h1><p>从左到右是原图、提前 {hours} 小时、同刻、推后 {hours} 小时。黄色框是候选外接框，红蓝为正负视线磁场，显示范围为 ±250 高斯。</p>']
    for row in rows:
        title = '匹配对照' if row['review_state']==CONTROL else '未匹配，待复核'
        fragments.append(f'<article><strong>{title} · {escape(row["date"])} · {row["case_id"]}</strong>')
        if row.get('asset'):
            fragments.append(f'<img src="{escape(row["asset"])}" alt="磁场多时刻对照">')
        fields = []
        for hour in (-hours,hours):
            value = correlation(row,hour)
            fields.append(f'{hour:+d} 小时相关 {value:.2f}' if value is not None else f'{hour:+d} 小时无可比磁场')
        centers = sum(len(n.get('nearby_positions',[])) for n in row.get('srs',{}).values())
        text = ' · '.join(fields+[f'前后通报的邻近位置记录 {centers} 条',f'连续谱配对 {row["continuum"]["state"]}'])
        fragments.append(f'<p>{escape(text)}</p></article>')
    return '\n'.join(fragments)


def continuum_index(dataset):
    result = defaultdict(list)
    for row in read_frozen(dataset,'observations.jsonl'):
        uri = row['uri']
        if row['valid'] and uri.startswith('@solar_obs/') and uri.endswith('.continuum.jpg'):
            result[row['time_utc']].append(uri)
    return result


def run(dataset,study,physical,output,source_cache=None,hours=6):
    if hours not in (6,12):
        raise ValueError('只比较预定的6或12小时时距')
    output = output_path(output,dataset)
    summary = read(study/'new-candidate-review-summary.json')
    experiment = read(study/'summary.json')
    path = study/'new-candidate-review.json'
    if (summary['test_accessed'] or experiment['test_accessed'] or experiment['state']!='completed'
            or summary['rows_sha256']!=digest(path)):
        raise ValueError('只能使用已登记的旧开发候选')
    queue = read(path)
    if Counter(r['review_state'] for r in queue)!={CONTROL:12,UNMATCHED:25}:
        raise ValueError('复核须包含固定25个待核验和12个匹配对照')
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    pools,receipts = allocate(physical)
    peers = continuum_index(dataset)
    protocol = {'code_sha256':digest(__file__),'neighbor_code_sha256':digest(Path(__file__).with_name('ar_hmi_candidate_neighbors.py')),
                'manifest_sha256':digest(dataset/'manifest-hashes.json'),'candidate_sha256':digest(path),'registered_summaries':receipts,
                'offset_hours':[-hours,hours],'rotation':'howard','descriptive_correlation_screen':CORRELATION_SCREEN,
                'after_frame_available_in_live_use':False,'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('同一复核任务的清单或协议改变')
    atomic_json(plan,protocol)
    identity = digest(plan)
    cases = []
    grouped = defaultdict(list)
    for i,item in enumerate(queue,1):
        uri = item['uri']
        x0,y0,x1,y1 = item['native_bbox']
        if uri not in known or not (0<=x0<x1<=SIZE and 0<=y0<y1<=SIZE) or item['date']!=known[uri]['date']:
            raise ValueError('候选源图或范围无效')
        grouped[uri].append((i,item))
    for uri,entries in grouped.items():
        if (output/'PAUSE').exists():
            atomic_json(output/'progress.json',{'state':'paused','done':len(cases),'total':len(queue),'updated_utc':now()})
            return
        missing = []
        for case_id,item in entries:
            todo = output/'records'/f'{case_id:02}.json'
            record = read(todo)
            if record:
                if (record['protocol_sha256']!=identity or record['uri']!=uri or record['bbox_xyxy']!=item['native_bbox']
                        or (record.get('asset') and record['asset_sha256']!=digest(output/record['asset']))):
                    raise ValueError('已完成的复核材料身份不同')
                cases.append(record)
            else:
                missing.append((case_id,item,todo))
        if not missing:
            continue
        image_path = data.source(uri)
        time = known[uri]['time_utc']
        matching = sorted(set(peers[time]))
        continuum = {'state':'missing_or_ambiguous','matches':len(matching)}
        if len(matching)==1:
            aux = data.source(matching[0])
            continuum = {**inspect_pair(read_native(image_path),read_native(aux)),'uri':matching[0],
                         'sha256':digest(aux),'utc':time}
        with Image.open(image_path) as raw:
            image = raw.convert('L')
        registered = pools['validation'].get(uri)
        if registered:
            stamp = datetime.strptime(FILENAME.fullmatch(image_path.name)[1],'%Y%m%d_%H%M%S')
            source = registered['source']
            folder = registered['folder']
            _,header,_,observed = checked_frame(folder/source['filename'],source,stamp)
            aligned_path = folder/'aligned-los.npy'
            if digest(aligned_path)!=registered['array_sha256']:
                raise ValueError('同刻配准磁图摘要变化')
            aligned = np.load(aligned_path,allow_pickle=False)
            registration = registered['registration']
            frames = {hour:neighbor(stamp+timedelta(hours=hour),output,source_cache) for hour in (-hours,hours)}
            bulletins = reports(lookup_day(observed),output/'sources/srs',observed,header,registration,source_cache)
        for case_id,item,todo in missing:
            record = {**item,'case_id':case_id,'bbox_xyxy':item['native_bbox'],'continuum':continuum,
                      'protocol_sha256':identity,'promotion_state':'manual_review_required'}
            if registered:
                if item['registered_field_sha256']!=registered['array_sha256']:
                    raise ValueError('候选所用磁图身份变化')
                asset = output/f'case-{case_id:02}.png'
                record = evaluate(record,image,aligned,header,registration,frames,bulletins,asset,observed,'howard')
            else:
                record['current_field_status'] = 'not_registered'
            atomic_json(todo,record)
            cases.append(record)
            atomic_json(output/'progress.json',{'state':'reviewing','done':len(cases),'total':len(queue),'updated_utc':now()})
    cases.sort(key=lambda r:r['case_id'])
    atomic_json(output/'cases.json',cases)
    commit(output/'review.html',lambda stream:stream.write(gallery(cases,hours).encode('utf-8')))
    report = {'state':'completed','counts':{role:temporal_stats([r for r in cases if r['review_state']==role],hours)
                                          for role in (CONTROL,UNMATCHED)},
              'offset_hours':[-hours,hours],
              'protocol_sha256':identity,'cases_sha256':digest(output/'cases.json'),
              'gallery_sha256':digest(output/'review.html'),'physically_confirmed_active_regions':0,
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','done':len(cases),'total':len(queue),'updated_utc':now()})
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','study','physical','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--source-cache',type=Path)
    parser.add_argument('--hours',type=int,choices=(6,12),default=6)
    args = parser.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
