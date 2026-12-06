"""Compare the frozen magnetic review queue to NOAA positions without declaring negatives."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import checked_frame, nearby
from .ar_srs_geometry_audit import load_coordinates
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .forecast_srs_availability import fetch, lookup_day, parse_srs, utc
from .journal import read
from .runtime import digest, exclusive, now, output_path


def acquire(day, cache, archived):
    filename = day.strftime('%Y%m%dSRS.txt')
    existing = archived/filename
    try:
        if existing.is_file():
            sha = digest(existing)
            if sha!=read(existing.with_suffix('.source.json'),{}).get('sha256'):
                raise ValueError('已有通报缓存内容无法核对')
            raw = existing.read_bytes()
            return raw,parse_srs(raw,day),sha
        report,sha = fetch(day,cache)
        return (cache/filename).read_bytes(),report,sha
    except (OSError,ValueError,KeyError) as error:
        return None,{'reason':str(error)},None


def project(archives, roles, observation, header, registration):
    sequences = {}
    for label,day in roles:
        raw,report,sha = archives[day]
        if raw is None:
            sequences[label] = report
            continue
        release = utc(report['issued_utc'])
        if report['corrected_marker'] or (release<=observation)!=(label=='prior'):
            sequences[label] = {'reason':'corrected_or_inconsistent_release','sha256':sha}
            continue
        points = load_coordinates(raw,report,observation if label=='prior' else release,header,registration)
        sequences[label] = {'points':points,'issued_utc':report['issued_utc'],'sha256':sha}
    return sequences


def render(image, reference, candidate, points, destination):
    y0,y1,x0,x1 = candidate['bbox']
    left,right = max(0,x0-28),min(1024,x1+28)
    top,bottom = max(0,y0-28),min(1024,y1+28)
    with Image.open(image) as source:
        gray = source.convert('L').crop((left,top,right,bottom)).convert('RGB')
    known = reference[top:bottom,left:right]>0
    matrix = np.asarray(gray).copy()
    matrix[known] = (.55*matrix[known]+.45*np.array([50,207,120])).astype(np.uint8)
    panel = Image.fromarray(matrix)
    draw = ImageDraw.Draw(panel)
    draw.rectangle((x0-left,y0-top,x1-1-left,y1-1-top),outline='#f7cf51')
    for name,(x,y) in points.items():
        if not (left<=x<right and top<=y<bottom):
            continue
        x,y = x-left,y-top
        draw.ellipse((x-4,y-4,x+4,y+4),outline='#61c7f9')
        draw.text((x+6,y+4),str(name),fill='#61c7f9')
    panel = panel.resize((3*panel.width,3*panel.height),Image.Resampling.NEAREST)
    commit(destination,lambda stream:panel.save(stream,format='PNG'))


def gallery(rows):
    documents = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>AR 候选通报位置复核</title>',
                 '<style>body{margin:2rem;background:#192432;color:#edf3f6;font:16px system-ui}article{padding:1rem;margin:1rem 0;background:#28394c}img{max-width:100%;height:auto}</style>',
                 '<h1>AR 候选通报位置复核</h1><p>黄色是候选外接框，绿色为数据集参考范围，蓝色点为投影后的前一份通报位置。位置记录用于提示复核，不能独立确定活动区边界或背景。</p>']
    for case in rows:
        if not case.get('figure'):
            continue
        explanation = '原可匹配，转人工复核' if case['lost_reference_options'] else '其他待复核候选'
        nearby_text = '、'.join(str(r['short_number']) for r in case['noaa']['prior'].get('nearby_positions',[])) or '无邻近记录'
        documents.append(f'<article><h2>{escape(case["date"])} · {explanation}</h2>'
                         f'<p>此前通报的邻近编号 {escape(nearby_text)}。候选与任何当前参考{"有" if case["reference_overlap"] else "无"}重叠。</p>'
                         f'<img src="{escape(case["figure"])}" alt="候选外框与通报邻近位置"></article>')
    return '\n'.join(documents)


def run(dataset,evidence,policy,physical,published,output):
    pointers = (evidence/'summary.json',policy/'summary.json')
    data_summary,policy_summary = (read(p) for p in pointers)
    registered = read(evidence/'protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (data_summary,policy_summary))
            or registered['data_sha256']!=manifest
            or data_summary['protocol_sha256']!=digest(evidence/'protocol.json')
            or read(policy/'protocol.json')['evidence_sha256']!=digest(pointers[0])
            or data_summary['parts']['development']['rows_sha256']!=digest(evidence/'development.json')
            or policy_summary['development_sha256']!=digest(policy/'development.json')):
        raise ValueError('复核只能使用冻结训练规则给出的开发队列')
    pairs,_ = allocate(physical)
    subjects = SegmentationDataset(dataset,'AR','validation')
    known = {v['uri']:v for v in subjects.rows}
    features = {v['uri']:v for v in read(evidence/'development.json')}
    queue = [r for r in read(policy/'development.json') if r['models']['display_and_field']['review']]
    if not queue or any(r['uri'] not in known or r['uri'] not in pairs['validation'] for r in queue):
        raise ValueError('复核候选应具备同刻已登记的开发磁图')
    day_map = {r['uri']:lookup_day(utc(known[r['uri']]['time_utc'])) for r in queue}
    days = sorted(set(day_map.values()) | {day+timedelta(days=1) for day in day_map.values()})
    plan = {'code_sha256':digest(__file__),'data_sha256':manifest,'evidence_sha256':digest(pointers[0]),
            'policy_sha256':digest(pointers[1]),'bulletin_days':[day.isoformat() for day in days],
            'scope':'Fixed review queue, prior & following positions; following forbidden for live automatic decisions.',
            'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('候选复核的输入版本改变')
    atomic_json(path,plan)
    with ThreadPoolExecutor(max_workers=6) as worker:
        archive = dict(zip(days,worker.map(lambda day:acquire(day,output/'srs',published/'srs'),days),strict=True))
    results = []
    illustrated = 0
    for row in queue:
        uri = row['uri']
        registered_pair = pairs['validation'][uri]
        source = registered_pair['source']
        if registered_pair['array_sha256']!=features[uri]['field_sha256']:
            raise ValueError('审查用坐标和磁证据不是同一配准资料')
        stamp = datetime.strptime(source['nominal_tai'],'%Y%m%d_%H%M%S')
        _,header,_,observation = checked_frame(registered_pair['folder']/source['filename'],source,stamp)
        day = day_map[uri]
        sequence = project(archive,(('prior',day),('following',day+timedelta(days=1))),observation,header,
                           registered_pair['registration'])
        decision = row['models']['display_and_field']
        items = features[uri]
        for index in decision['review']:
            candidate = items['candidates'][index]
            y0,y1,x0,x1 = candidate['bbox']
            locations = {}
            for name,record in sequence.items():
                locations[name] = {**{k:v for k,v in record.items() if k!='points'},
                                  'nearby_positions':nearby(record['points'],[x0,y0,x1,y1])} if 'points' in record else record
            ids = [identifier for identifier,area,hits in zip(items['reference_ids'],items['reference_areas'],
                                                              candidate['hits'],strict=True)
                   if 4*hits>=3*area and 2*hits>=candidate['area']]
            lost = sorted(set(ids)&set(decision['lost']))
            item = {'uri':uri,'date':row['date'],'candidate_index':index,'bbox':candidate['bbox'],'area':candidate['area'],
                    'reference_overlap':bool(any(candidate['hits'])),'lost_reference_options':lost,
                    'noaa':locations,'confirmed_background':False}
            if lost or ('nearby_positions' in locations['prior'] and locations['prior']['nearby_positions'] and illustrated<9):
                reference = np.load(subjects.source(known[uri]['mask_uri']),allow_pickle=False)
                filename = output/'images'/f'{len(results)+1:03}.png'
                render(subjects.source(uri),reference,candidate,sequence['prior'].get('points',{}),filename)
                item.update(figure=filename.relative_to(output).as_posix(),figure_sha256=digest(filename))
                illustrated += 1
            results.append(item)
    if len(results)!=policy_summary['outcomes']['display_and_field']['review']:
        raise ValueError('NOAA复核没有涵盖所有锁定待复核候选')
    atomic_json(output/'rows.json',results)
    page=output/'低分候选通报复核.html'
    commit(page,lambda stream:stream.write(gallery(results).encode('utf-8')))
    counts = {}
    for name in ('prior','following'):
        records=[r['noaa'][name] for r in results]
        counts[name]={'projected':sum('nearby_positions' in v for v in records),
                      'nearby':sum(bool(v.get('nearby_positions')) for v in records),
                      'missing_or_unusable':sum('nearby_positions' not in v for v in records)}
    result = {'state':'completed','candidates':len(results),'images':len(queue),'reports':counts,
              'evidence_groups':dict(Counter('overlap' if r['reference_overlap'] else 'non_overlap' for r in results)),
              'original_matches_deferred':[r for r in results if r['lost_reference_options']],
              'confirmed_backgrounds':0,'gallery_sha256':digest(page),'rows_sha256':digest(output/'rows.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','evidence','policy','physical','published','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
