"""Build an observation-backed review set for hard AR training examples."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw

from .ar_continuum_geometry import inspect_pair, read_native
from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import checked_frame, evaluate, nominal
from .ar_hmi_region_audit import measure
from .ar_hmi_registration import FILENAME, review, snapshot
from .ar_three_view_continuum import local_measure
from .ar_three_view_observations import continuum_index
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .journal import read
from .runtime import digest, exclusive, now, output_path


OFFSETS = (-12, 12)
CORRELATION = .60
AWAY = 'unmatched_away_from_reference'


def selected_cases(rows):
    return [({**r, 'cases': [*r['small_references'],
                             *(c for c in r['candidates'] if c['role'] == AWAY)]})
            for r in rows if r['small_references'] or any(c['role'] == AWAY for c in r['candidates'])]


def obtain(stamp, destination, cache, network):
    name = nominal(stamp)
    archived = cache.get(name)
    if archived is None and not network:
        return None, {'reason': 'no_local_physical_source'}
    try:
        path, receipt = snapshot({'uri': f'hmi.m_720s.{name}_TAI.1.magnetogram.jpg'}, destination, archived)
        return path, receipt
    except (OSError, ValueError) as error:
        return None, {'reason': str(error)}


def read_frame(acquired, stamp):
    path, receipt = acquired
    if path is None:
        return None, receipt
    try:
        return checked_frame(path, receipt, stamp), receipt
    except (OSError, ValueError, KeyError) as error:
        return None, {'reason': str(error), 'source_receipt': receipt}


def stage(candidate, temporal):
    if candidate['role'] != AWAY:
        return 'existing_small_reference'
    measured = [n.get('candidate_box', {}).get('signed_correlation') for n in temporal.values()]
    supported = sum(value is not None and value >= CORRELATION for value in measured)
    if supported == 2:
        return 'repeated_magnetic_structure_pending_review'
    return 'unresolved_background_candidate'


def overlay(gray, continuum, ref, box, mask, destination):
    x0, y0, x1, y1 = box
    area = max(0,x0-20), max(0,y0-20), min(gray.width,x1+20), min(gray.height,y1+20)
    left, top, right, bottom = area
    original = gray.crop(area).convert('RGB')
    light = continuum.crop(area).convert('RGB') if continuum else Image.new('RGB', original.size, '#141c25')
    canvas = Image.new('RGB',(original.width*3,original.height))
    marked = original.copy()
    px = np.asarray(marked).copy()
    predicted = np.zeros(px.shape[:2], dtype=bool)
    predicted[y0-top:y1-top,x0-left:x1-left] = mask
    known = ref[top:bottom,left:right] > 0
    for region, color in ((known, (59,211,136)), (predicted, (252,194,75))):
        px[region] = (.52*px[region]+.48*np.asarray(color)).astype(np.uint8)
    for i, view in enumerate((original, Image.fromarray(px), light)):
        ImageDraw.Draw(view).rectangle((x0-left,y0-top,x1-left-1,y1-top-1), outline='#fae18a')
        canvas.paste(view,(i*original.width,0))
    canvas = canvas.resize((2*canvas.width, 2*canvas.height),Image.Resampling.NEAREST)
    commit(destination,lambda stream:canvas.save(stream,format='PNG'))


def gallery(cases):
    text = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>AR 弱小活动区与难背景复核</title>',
            '<style>body{margin:2rem;background:#141c25;color:#f3f6fa;font:16px system-ui}article{background:#243448;padding:1rem;margin:1rem 0}img{display:block;max-width:100%;margin:.7rem 0}</style>',
            '<h1>AR 弱小活动区与难背景复核</h1><p>上图从左至右为原磁图、人工范围（绿）与候选（黄）、同刻连续谱。下图为原图及提前12小时、同刻、推后12小时的磁场。时序一致说明磁结构可复现，活动区身份仍需核对。空黑观测框表示缺测。</p>']
    titles = {'existing_small_reference':'已有小活动区',
              'repeated_magnetic_structure_pending_review':'时序磁结构，待复核',
              'unresolved_background_candidate':'未匹配，背景性质待复核'}
    for item in cases:
        correlations = []
        for hour in OFFSETS:
            measured = item['neighbors'].get(str(hour),{}).get('candidate_box',{}).get('signed_correlation')
            correlations.append(f'{hour:+d}小时 {measured:.2f}' if measured is not None else f'{hour:+d}小时缺测')
        noaa = '、'.join(map(str,item['noaa_ids'])) or '无登记'
        text.append(f'<article><h2>{escape(item["id"])} · {escape(titles[item["review_state"]])}</h2>'
                    f'<p>{escape(item["time_utc"])} · 图中 NOAA 编号 {escape(noaa)} · 面积 {item["area"]} 像素</p>'
                    f'<img src="{escape(item["overlay_asset"])}" alt="候选和连续谱局部图">')
        if item.get('temporal_asset'):
            text.append(f'<img src="{escape(item["temporal_asset"])}" alt="带时间配准的视向磁场">')
        text.append(f'<p>{escape(" · ".join(correlations))} · 连续谱配对 {escape(item["continuum"]["state"])}</p></article>')
    return '\n'.join(text)


def run(dataset, mining, physical, cache_root, output, network):
    summary = read(mining/'summary.json')
    old = read(mining/'protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (summary['state'] != 'completed' or summary['test_accessed'] or old['test_accessed']
            or old['manifest_sha256'] != manifest or summary['protocol_sha256'] != digest(mining/'protocol.json')
            or summary['rows_sha256'] != digest(mining/'rows.json')):
        raise ValueError('候选名单身份变化，必须重新登记')
    data = SegmentationDataset(dataset,'AR','train')
    known = {r['uri']:r for r in data.rows}
    rows = selected_cases(read(mining/'rows.json'))
    if len({r['uri'] for r in rows}) != len(rows) or any(r['uri'] not in known for r in rows):
        raise ValueError('复核名单必须来自隔离训练图')
    new, receipts = allocate(physical)
    registered = new['train']
    peers = continuum_index(dataset)
    discovered = {}
    for root in (physical,cache_root):
        for entry in sorted(root.rglob('source.json')):
            source = read(entry)
            if isinstance(source,dict) and (key := source.get('nominal_tai')) and source.get('sha256'):
                discovered.setdefault(key,entry.parent)
    protocol = {'code_sha256':digest(__file__), 'manifest_sha256':manifest,
                'candidate_sha256':summary['rows_sha256'], 'registered_sources':receipts,
                'image_uris':[r['uri'] for r in rows], 'neighbor_hours':list(OFFSETS), 'allow_public_archive':network,
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan) != protocol:
        raise ValueError('物理复核版本不同')
    atomic_json(plan,protocol)
    identity = digest(plan)
    completed = []
    total = sum(len(r['cases']) for r in rows)
    jobs = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        def queue(row):
            stamp = datetime.strptime(FILENAME.fullmatch(Path(row['uri']).name)[1],'%Y%m%d_%H%M%S')
            for moment in (stamp, *(stamp+timedelta(hours=h) for h in OFFSETS)):
                key = nominal(moment)
                if key not in jobs:
                    jobs[key] = pool.submit(obtain,moment,output/'archive'/key,discovered,network)
            return stamp

        stamps = {r['uri']:queue(r) for r in rows}
        for i, row in enumerate(rows,1):
            if (output/'PAUSE').exists():
                for job in jobs.values():
                    job.cancel()
                return {'state':'paused','processed':len(completed),'total':total}
            saved = output/'records'/f'{i:03}.json'
            cached = read(saved)
            if cached:
                if (cached['protocol_sha256'] != identity or cached['uri'] != row['uri']
                        or any(digest(output/item[key]) != item[key+'_sha256'] for item in cached['cases']
                               for key in ('overlay_asset','temporal_asset') if item.get(key))):
                    raise ValueError('已完成复核材料身份变化')
                completed.extend(cached['cases'])
                continue
            frozen = known[row['uri']]
            if any(row[key] != frozen[key] for key in ('mask_uri','time_utc','noaa_ids')):
                raise ValueError('训练元数据或标签身份不一致')
            stamp = stamps[row['uri']]
            frame_data, source = read_frame(jobs[nominal(stamp)].result(),stamp)
            match = registered.get(row['uri'])
            if match is None and frame_data is not None:
                loc = output/'archive'/nominal(stamp)
                match = {**review(data,frozen,'train',loc,None),'folder':loc}
            field = validate_field(match) if match and match['state']=='display_alignment_supported' else None
            image_path = data.source(row['uri'])
            if digest(image_path) != row['image_sha256'] or digest(mining/row['raster']) != row['raster_sha256']:
                raise ValueError('显示磁图或候选网格已变更')
            gray = Image.fromarray(read_native(image_path))
            native = np.asarray(gray)
            ref = np.load(data.source(row['mask_uri']),allow_pickle=False)
            with np.load(mining/row['raster'],allow_pickle=False) as array:
                raster = array['labels']
            view = None
            matches = sorted(set(peers[frozen['time_utc']]))
            alignment = {'state':'missing_or_ambiguous','matches':len(matches)}
            if len(matches)==1:
                aux = data.source(matches[0])
                view = read_native(aux)
                alignment = {**inspect_pair(native,view),'uri':matches[0],'sha256':digest(aux)}
            records = []
            frames = {}
            for hour in OFFSETS:
                other = stamp+timedelta(hours=hour)
                frames[hour] = read_frame(jobs[nominal(other)].result(),other)
            for candidate in row['cases']:
                is_proposal = candidate['role']==AWAY
                x0,y0,x1,y1 = candidate['bbox_xyxy']
                box = np.s_[y0:y1,x0:x1]
                mask = (raster if is_proposal else ref)[box]==candidate['id']
                if int(mask.sum()) != candidate['area']:
                    raise ValueError('参考或预测轮廓与登记面积不符')
                ident = f'{i:03}-{"C" if is_proposal else "R"}{candidate["id"]}'
                visual = output/'images'/f'{ident}.png'
                overlay(gray,Image.fromarray(view) if view is not None else None,ref,candidate['bbox_xyxy'],
                        mask if is_proposal else np.zeros_like(mask),visual)
                current = {**candidate,'source_case_id':candidate['id'],'id':ident,'uri':row['uri'],
                           'time_utc':row['time_utc'],'noaa_ids':row['noaa_ids'],
                           'same_time_fits':{'state':'aligned' if field is not None else 'unavailable_or_invalid',
                                             'receipt':source,'aligned_sha256':match.get('array_sha256') if match else None},
                           'continuum':alignment,'neighbors':{},'overlay_asset':visual.relative_to(output).as_posix(),
                           'overlay_asset_sha256':digest(visual),'approved_training_background':False}
                if alignment['state']=='supported_display_pair':
                    shape = SimpleNamespace(box=(y0,y1,x0,x1),patch=mask,area=candidate['area'])
                    current['continuum'] = {**alignment,'local':local_measure(view,field,shape)}
                if field is not None:
                    current['physical'] = measure(field,native,box,mask)
                if field is not None and frame_data is not None:
                    aligned_sha = match['source']['sha256']
                    if aligned_sha != source['sha256']:
                        raise ValueError('同刻原始磁图和配准缓存的来源不同')
                    _, header, _, observed = frame_data
                    temporal = output/'images'/f'{ident}-time.png'
                    series = evaluate({'bbox_xyxy':candidate['bbox_xyxy']},gray,field,header,
                                      match['registration'],frames,{},temporal,observed,'howard')
                    current.update(neighbors=series['neighbors'],temporal_asset=temporal.relative_to(output).as_posix(),
                                   temporal_asset_sha256=series['asset_sha256'])
                current['review_state'] = stage(candidate,current['neighbors'])
                records.append(current)
            atomic_json(saved,{'protocol_sha256':identity,'uri':row['uri'],'cases':records})
            completed.extend(records)
            atomic_json(output/'progress.json',{'state':'running','stage':'observations','pid':os.getpid(),
                                                 'processed':len(completed),'total':total,'updated_utc':now()})
    atomic_json(output/'cases.json',completed)
    page = output/'弱小活动区与难背景复核.html'
    commit(page,lambda stream:stream.write(gallery(completed).encode('utf-8')))
    return {'state':'completed','images':len(rows),'cases':len(completed),
            'case_states':dict(Counter(r['review_state'] for r in completed)),
            'aligned_cases':sum(r['same_time_fits']['state']=='aligned' for r in completed),
            'continuum_geom_supported':sum(r['continuum']['state']=='supported_display_pair' for r in completed),
            'bilateral_measured':sum(all(r['neighbors'].get(str(h),{}).get('candidate_box',{}).get('state')=='measured'
                                         for h in OFFSETS) for r in completed),
            'confirmed_backgrounds':0,'test_accessed':False,'deployed':False,'gallery_sha256':digest(page),
            'cases_sha256':digest(output/'cases.json'),'protocol_sha256':identity,'updated_utc':now()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','mining','physical','cache-root','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    parser.add_argument('--network',action='store_true')
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            result = run(**vars(args))
            if result['state']=='completed':
                atomic_json(args.output/'summary.json',result)
            atomic_json(args.output/'progress.json',result)
            print(result,flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
