"""Verify frozen candidate footprints in adjacent measured HMI frames."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import binary_erosion

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import carrington_drift, checked_frame, compare_fields, inverse_disk, panel, projected_disk
from .ar_hmi_registration import FILENAME, SIZE, sample, snapshot
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .hmi_source_audit import tai_utc
from .journal import read
from .runtime import digest, exclusive, now, output_path


OFFSETS = (-1, 1)
MIN_VIEW = .20


def project(context, frame, y, x):
    header, registration, field, observed = context
    raw, other, grid, when = frame
    lat, lon, mu = inverse_disk(x,y,header,registration)
    shift = carrington_drift(lat,(when-observed).total_seconds())
    u,v,visible = projected_disk(lat,lon+shift,other,registration)
    valid = (mu>=MIN_VIEW) & (visible>=MIN_VIEW) & np.isfinite(u) & np.isfinite(v)
    moved = sample(raw,grid,registration['orientation'],registration['adjustment_xy_scale'],u,v)
    return field[y,x],np.where(valid,moved,np.nan),u,v,valid


def measure(context, frame, mask):
    y,x = np.nonzero(mask)
    current, earlier, px, py, valid = project(context,frame,y,x)
    score = compare_fields(current,earlier,np.ones(y.shape,dtype=bool))
    # Compare against the same pixels sampled away from the predicted position.
    span = max(20, int(max(np.ptp(y),np.ptp(x)))+8)
    raw,_,grid,_ = frame
    _,reg,_,_ = context
    controls = []
    for dy,dx in ((0,-span),(0,span),(-span,0),(span,0),(-span,-span),(span,span),(-span,span),(span,-span)):
        displaced = sample(raw,grid,reg['orientation'],reg['adjustment_xy_scale'],px+dx,py+dy)
        result = compare_fields(current,np.where(valid,displaced,np.nan),np.ones(y.shape,dtype=bool))
        if result.get('signed_correlation') is not None:
            controls.append(result['signed_correlation'])
    aligned = score.get('signed_correlation')
    return {**score,'control_comparisons':len(controls),
            'control_median':float(np.median(controls)) if controls else None,
            'specificity_margin':aligned-float(np.median(controls)) if aligned is not None and controls else None}


def plot(gray, context, frames, masks, filename):
    combined = np.logical_or.reduce(masks)
    yi,xi = np.nonzero(combined)
    left,right = max(0,int(xi.min())-24),min(SIZE,int(xi.max())+25)
    top,bottom = max(0,int(yi.min())-24),min(SIZE,int(yi.max())+25)
    y,x = np.mgrid[top:bottom,left:right]
    box = np.s_[top:bottom,left:right]
    images = [gray.crop((left,top,right,bottom)),
              panel(project(context,frames[-1],y,x)[1] if frames[-1] else np.full(y.shape,np.nan)),
              panel(context[2][box]),
              panel(project(context,frames[1],y,x)[1] if frames[1] else np.full(y.shape,np.nan))]
    sheet = Image.new('RGB',(4*gray.crop((left,top,right,bottom)).width+9,bottom-top),(26,38,48))
    for i,im in enumerate(images):
        rgb = np.array(im.convert('RGB'))
        for mask,color in zip(masks,((255,204,58),(79,234,171))):
            cut = mask[box]
            rgb[cut & ~binary_erosion(cut)] = color
        sheet.paste(Image.fromarray(rgb),(i*(right-left+3),0))
    commit(filename,lambda f:sheet.save(f,format='PNG'))


def render(rows):
    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>活动区小时观测核对</title><style>body{font:16px/1.65 system-ui;background:#eef3f6;color:#1d3240;max-width:1000px;margin:auto;padding:18px}article{background:white;border:1px solid #d3dfe7;margin:1rem 0;padding:16px}img{max-width:100%;height:auto}small{overflow-wrap:anywhere}</style>',
            '<h1>活动区小时观测核对</h1><p>从左到右是原图、较早一小时、同刻实测与较晚一小时。图中时差使用观测 UTC，轮廓投影到同一个坐标网格。黄色和绿色标记不同候选。深色空格表示观测缺失或质量未通过。</p><p>相关系数用于核对磁结构是否复现。附近偏移对照不构成真实无活动区样本。</p>']
    labels = {'review':'候选归属待核验','lost':'旧归组丢失原匹配','gained':'旧归组找回参考区域'}
    for row in rows:
        details = []
        for m in row['components']:
            texts = []
            for side,score in m['measurements'].items():
                value = score.get('signed_correlation')
                strength = score.get('specificity_margin')
                desc = (f'相关 {value:.2f}，比偏移对照高 {strength:.2f}' if value is not None and strength is not None
                        else f'相关 {value:.2f}' if value is not None else '无有效测量')
                texts.append(f'{side} 小时 {desc}')
            details.append(f'<li>候选 {m["component"]} · {"；".join(texts)}</li>')
        page.append(f'<article><h2>{labels[row["kind"]]} · {escape(row["utc"])}</h2>'
                    f'<img src="{row["asset"]}" loading="lazy" alt="同一位置四幅磁图对照"><ul>{"".join(details)}</ul>'
                    f'<small>{escape(row["uri"])}</small></article>')
    return '\n'.join(page)+'</html>'


def run(dataset, frozen, consensus, physical, output):
    version, receipt = read(frozen/'candidate.json'), read(frozen/'summary.json')
    audit = read(consensus/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    changes = consensus/'known-development-changes.json'
    if (any(r['test_accessed'] for r in (version,receipt,audit)) or version['data_sha256']!=manifest
            or receipt['version_sha256']!=digest(frozen/'candidate.json')
            or receipt['rows_sha256']!=digest(frozen/'masks.json')
            or audit['catalog_sha256']!=digest(consensus/'review-catalog.json')
            or audit['rows_sha256']['development']!=digest(consensus/'development.json')):
        raise ValueError('资料没有通过冻结身份校验')
    geometry = {r['uri']:r['geometry_pairs'] for r in read(consensus/'development.json')}
    requested = defaultdict(list)
    for row in read(consensus/'review-catalog.json'):
        if row['priority']=='verified_active_context':
            requested[row['uri']].append(('review',[row['id']]))
    for row in read(changes):
        if row['pairs']!=geometry[row['uri']] or len(row['pairs'])!=1 or bool(row['lost'])==bool(row['gained']):
            raise ValueError('旧归组案例与冻结逐图结果不一致')
        requested[row['uri']].append(('lost' if row['lost'] else 'gained',row['pairs'][0]['ids']))
    counts = Counter(kind for v in requested.values() for kind,_ in v)
    if counts!={'review':5,'lost':3,'gained':13}:
        raise ValueError('需保留全部优先核对与已知变化案例')
    pool, sources = training_pool(physical,manifest)
    records = pool['validation']
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    if not set(requested)<=set(known):
        raise ValueError('邻帧只能用于原开发图')
    plan = {'code_sha256':digest(__file__),'input':audit['catalog_sha256'],'changes_sha256':digest(changes),
            'candidate_sha256':receipt['version_sha256'],'sources':sources,'offset_hours':list(OFFSETS),
            'cases':dict(counts),'test_accessed':False,'calibration_accessed':False,'deployed':False,
            'scope':'Retrospective adjacent magnetograms, development only; no changed predictions or references.'}
    p = output/'protocol.json'
    if p.exists() and read(p)!=plan:
        raise ValueError('邻帧核对协议变化')
    atomic_json(p,plan)

    times = {uri:datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S') for uri in requested}
    nearby = sorted({t+timedelta(hours=h) for u,t in times.items() if u in records for h in OFFSETS})

    def acquire(stamp):
        name = stamp.strftime('%Y%m%d_%H%M%S')
        try:
            return snapshot({'uri':f'hmi.m_720s.{name}_TAI.3.magnetogram.jpg'},output/'sources'/name),None
        except (OSError,ValueError,KeyError) as exc:
            return None,str(exc)

    with ThreadPoolExecutor(max_workers=4) as executor:
        temporal = dict(zip(nearby,executor.map(acquire,nearby),strict=True))

    masks = {r['uri']:r for r in read(frozen/'masks.json')}
    rows, coverage = [],[]
    for i,(uri,items) in enumerate(sorted(requested.items()),1):
        if (output/'PAUSE').exists():
            raise InterruptedError('已安全暂停，邻帧可从缓存恢复')
        if uri not in records:
            coverage.extend({'uri':uri,'kind':kind,'components':ids,'reason':'no_registered_base_magnetogram'} for kind,ids in items)
            continue
        base = records[uri]
        _,header,_,observed = checked_frame(base['folder']/base['source']['filename'],base['source'],times[uri])
        if tai_utc(header['T_REC'])!=datetime.fromisoformat(known[uri]['time_utc']):
            raise ValueError('原磁图观测时刻不一致')
        current = header,base['registration'],validate_field(base),observed
        frames, proof = {},{}
        for hour in OFFSETS:
            stamp = times[uri]+timedelta(hours=hour)
            cached, failure = temporal[stamp]
            frames[hour] = None
            proof[str(hour)] = {'nominal_tai':stamp.isoformat()}
            if cached:
                path,source = cached
                proof[str(hour)]['source'] = source
                try:
                    frames[hour] = checked_frame(path,source,stamp)
                except (OSError,ValueError,KeyError) as exc:
                    failure = str(exc)
            if failure:
                proof[str(hour)]['reason'] = failure
            else:
                proof[str(hour)]['observed_utc'] = frames[hour][3].isoformat()
        entry = masks[uri]
        path = frozen/entry['asset']
        if digest(path)!=entry['mask_sha256']:
            raise ValueError('活动区编号掩膜变化')
        with Image.open(path) as png:
            native = np.asarray(png)
        with Image.open(data.source(uri)) as raw:
            gray = raw.convert('L')
        for kind,ids in items:
            regions = [native==component for component in ids]
            if not all(c.any() for c in regions):
                raise ValueError('冻结候选缺少像素')
            values = []
            for component,region in zip(ids,regions,strict=True):
                metrics = {str(h):measure(current,frames[h],region) if frames[h] else {'state':'unavailable'} for h in OFFSETS}
                consistent = all((m.get('signed_correlation') or 0)>=.60 and m['control_comparisons']>=6
                                 and (m.get('specificity_margin') or 0)>=.20 for m in metrics.values())
                values.append({'component':component,'measurements':metrics,'aligned_both_sides':consistent})
            asset = output/'images'/f'{len(rows)+1:03}.png'
            plot(gray,current,frames,regions,asset)
            rows.append({'uri':uri,'utc':observed.isoformat(),'kind':kind,'components':values,'sources':proof,
                         'current_source_sha256':base['source']['sha256'],
                         'asset':asset.relative_to(output).as_posix(),'asset_sha256':digest(asset)})
        atomic_json(output/'progress.json',{'state':'checking','processed':i,'total':len(requested)})
    atomic_json(output/'cases.json',rows)
    atomic_json(output/'unavailable.json',coverage)
    html = output/'活动区小时观测核对.html'
    commit(html,lambda f:f.write(render(rows).encode('utf-8')))
    groups = {}
    for kind in counts:
        selected = [r for r in rows if r['kind']==kind]
        groups[kind] = {'planned_cases':counts[kind],'cases_with_base':len(selected),'components':sum(len(r['components']) for r in selected),
            'two_sided_supported':sum(all(m['aligned_both_sides'] for m in r['components']) for r in selected),
            'cases_with_two_measured_frames':sum(all(m['measurements'][str(h)].get('signed_correlation') is not None
                for m in r['components'] for h in OFFSETS) for r in selected)}
    result = {'state':'completed','groups':groups,'unique_neighbor_frames':len(nearby),'test_accessed':False,
              'cases_sha256':digest(output/'cases.json'),'html_sha256':digest(html),
              'protocol_sha256':digest(p),'used_for_prediction':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed'})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','frozen','consensus','physical','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'run.lock'):
        print(run(**vars(args)),flush=True)
