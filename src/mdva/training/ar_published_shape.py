"""Replay the published crop-mask method with held-out and timely independent location inputs."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import binary_dilation, binary_fill_holes, find_objects, label

from .ar_candidate_consensus import MODELS
from .ar_fits_display_bridge import allocate
from .ar_hmi_registration import fits_field
from .ar_protected_merge import gate, matched_ids
from .ar_srs_geometry_audit import load_coordinates
from .ar_three_view_select import as_mask, prepare
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_srs_availability import fetch, lookup_day, parse_srs, utc
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, exclusive, now, output_path


PAPER = 'https://www.nature.com/articles/s41597-026-08005-5'
SCALES = (.05,.1,.3,.6,1.,1.5,2.)
WINDOWS = (40,64)
POLICIES = ('standalone','add_disjoint','safe_replace')


def disk(radius):
    y,x = np.ogrid[-radius:radius+1,-radius:radius+1]
    return (x*x+y*y<=radius*radius).astype(np.uint8)


def published_mask(field, magnitudes=True):
    """Reconstruct the published multi-scale vote in one bounded raster window."""
    finite = np.isfinite(field)
    if not finite.any():
        return finite
    values = np.abs(field[finite]) if magnitudes else field[finite]
    lo,hi = float(values.min()), float(values.max())
    if hi<=lo:
        return np.zeros_like(finite)
    data = np.zeros_like(field,dtype=np.float32)
    data[finite] = (values-lo)/(hi-lo)
    size = max(field.shape)
    votes = np.zeros(field.shape,dtype=np.uint8)
    open_filter,close_filter = disk(2),disk(3)
    minimum = max(1,int(.003*size*size))
    for factor in SCALES:
        smooth = cv2.GaussianBlur(data,(0,0),sigmaX=factor*size/20)
        proposal = finite & (smooth>np.percentile(smooth[finite],40)+.2*float(smooth[finite].max()))
        counts, components, stats, _ = cv2.connectedComponentsWithStats(proposal.astype(np.uint8),connectivity=8)
        keep = stats[:counts,cv2.CC_STAT_AREA]>=minimum
        keep[0] = False
        clean = cv2.morphologyEx(keep[components].astype(np.uint8),cv2.MORPH_OPEN,open_filter)
        votes += cv2.morphologyEx(clean,cv2.MORPH_CLOSE,close_filter)
    extent = disk(max(size//100,5))
    mask = cv2.dilate((votes>len(SCALES)//2).astype(np.uint8),extent)
    closed = cv2.morphologyEx(mask,cv2.MORPH_CLOSE,extent)>0
    return binary_fill_holes(closed)&finite


def around(field, xy, side):
    x,y = (int(round(value)) for value in xy)
    top,left = y-side//2,x-side//2
    y0,y1 = max(0,top),min(field.shape[0],top+side)
    x0,x1 = max(0,left),min(field.shape[1],left+side)
    if y1<=y0 or x1<=x0:
        return None
    window = (slice(y0,y1),slice(x0,x1))
    chosen = published_mask(field[window])
    if not chosen.any():
        return None
    yy,xx = np.ogrid[y0:y1,x0:x1]
    distance = (xx-xy[0])**2+(yy-xy[1])**2
    # Keep the component whose observed structure lies nearest the reported position.
    components, _ = label(chosen)
    nearest = np.argmin(np.where(chosen,distance,np.inf))
    if distance.ravel()[nearest]>(side/3)**2:
        return None
    return window, components==components.ravel()[nearest]


def receipt_map(roots):
    paths = defaultdict(list)
    for root in roots:
        for path in root.rglob('*SRS.txt'):
            receipt = read(path.with_suffix('.source.json'),{})
            if receipt.get('sha256'):
                paths[path.name].append((path,receipt['sha256']))
    return paths


def acquire(date, cache, registry):
    filename = date.strftime('%Y%m%dSRS.txt')
    files = registry.get(filename,[])
    fingerprints = {sha for _,sha in files}
    if len(fingerprints)>1:
        return None,None,{'state':'multiple_cached_revisions'}
    if files:
        path,sha = files[0]
        if digest(path)!=sha:
            raise ValueError('NOAA 通报缓存指纹变化')
    else:
        try:
            _,sha = fetch(date,cache,retain_beyond_limb=True)
        except (ValueError,OSError) as error:
            return None,None,{'state':'download_failed','reason':str(error)}
        path = cache/filename
    raw = path.read_bytes()
    try:
        report = parse_srs(raw,date,retain_beyond_limb=True)
    except ValueError as error:
        return None,None,{'state':'invalid_srs','reason':str(error),'sha256':sha}
    return report,raw,{'state':'available','sha256':sha,'issued_utc':report['issued_utc']}


def accept(base, pieces, policy):
    if policy=='standalone':
        result = np.zeros_like(base)
    else:
        result = base.copy()
    anchors,_ = label(base)
    bounds = find_objects(anchors)
    replaced = set()
    actions = []
    for noaa,window,candidate in pieces:
        crop = (slice(max(0,window[0].start-1),min(base.shape[0],window[0].stop+1)),
                slice(max(0,window[1].start-1),min(base.shape[1],window[1].stop+1)))
        y,x = window[0].start-crop[0].start,window[1].start-crop[1].start
        pad = np.zeros(result[crop].shape,dtype=bool)
        pad[y:y+candidate.shape[0],x:x+candidate.shape[1]] = candidate
        expanded = binary_dilation(pad)
        footprint = pad|expanded
        ids = set(anchors[crop][footprint])-{0} if policy!='standalone' else set()
        if not ids and not np.any(result[crop]&footprint):
            result[window] |= candidate
            actions.append({'number':noaa,'action':'added'})
            continue
        if policy!='safe_replace' or len(ids)!=1:
            continue
        ident, = ids
        if ident in replaced:
            continue
        was = anchors[bounds[ident-1]]==ident
        kept = int(np.count_nonzero(candidate & (anchors[window]==ident)))
        was_area = int(was.sum())
        if (kept<.80*was_area or candidate.sum()>2*was_area
                or np.any(result[crop]&footprint&(anchors[crop]!=ident))):
            continue
        result[bounds[ident-1]] &= ~was
        result[window] |= candidate
        replaced.add(ident)
        actions.append({'number':noaa,'action':'replaced'})
    return result,actions


def reference_geometry(field, reference, matched):
    counts = Counter()
    for identity,window in enumerate(find_objects(reference),1):
        if window is None:
            continue
        mask = reference[window]==identity
        area = int(mask.sum())
        if identity in matched:
            groups = ['baseline_matched']
        else:
            groups = ['baseline_missed']
        if area<256:
            groups.append('small')
        for group in groups:
            counts[group+'_total'] += 1
        if np.mean(np.isfinite(field[window][mask]))<.95:
            continue
        padded = (slice(max(0,window[0].start-6),min(field.shape[0],window[0].stop+6)),
                  slice(max(0,window[1].start-6),min(field.shape[1],window[1].stop+6)))
        out = published_mask(field[padded])
        common = int(np.count_nonzero(out & (reference[padded]==identity)))
        for group in groups:
            counts[group+'_observed'] += 1
            counts[group+'_matches'] += int(4*common>=3*area and 2*common>=out.sum() and common>0)
    return dict(counts)


def evaluate(groups, pool, corpus, archives, targets, output):
    rows = []
    choices = [(side,policy) for side in WINDOWS for policy in POLICIES]
    for i, item in enumerate(groups,1):
        data, metadata, record, partition = item
        uri = metadata['uri']
        ref = np.load(data.source(metadata['mask_uri']),allow_pickle=False)
        shapes = prepare(corpus/partition/record['file'],record)
        base = as_mask([v for v in shapes if v.view==0])
        control = record['scores'][MODELS[0]]
        if pair_regions(base,ref,'AR')!=control:
            raise ValueError('冻结增强对照未复现')
        report, raw, receipt = archives[lookup_day(utc(metadata['time_utc']))]
        ready = pool[metadata['split']].get(uri)
        positions = {}
        geometry = {}
        field = None
        before = matched_ids(control)
        if ready:
            field = validate_field(ready)
            geometry = reference_geometry(field,ref,before)
            src = ready['source']
            p = ready['folder']/src['filename']
            actual = utc(ready['observed_utc'])
            if (utc(ready['time_utc'])!=utc(metadata['time_utc']) or digest(p)!=src['sha256']
                    or abs((actual-utc(metadata['time_utc'])).total_seconds())>60):
                raise ValueError('FITS 与冻结时刻或指纹不一致')
            if report:
                _, header = fits_field(p)
                positions = load_coordinates(raw,report,min(actual,utc(metadata['time_utc'])),header,ready['registration'])
        pieces = {}
        for side in WINDOWS:
            pieces[side] = []
            for noaa, xy in positions.items():
                match = around(field,xy,side)
                if match:
                    pieces[side].append((noaa,*match))
        options = {}
        for side,policy in choices:
            after,actions = accept(base,pieces[side],policy)
            score = pair_regions(after,ref,'AR') if actions or policy=='standalone' else control
            gained = matched_ids(score)-before
            options[f'{side}_{policy}'] = {'score':score,'actions':actions,'gained':sorted(gained),
                                          'lost':sorted(before-matched_ids(score)),
                                          'recovered_complete_misses':sorted(v for v in gained if (uri,v) in targets)}
        rows.append({'uri':uri,'date':metadata['date'],'control':control,'published_shape_with_reference_window':geometry,
                     'has_physical_field':bool(ready),'locations':positions,'srs':receipt,'results':options})
        if i%16==0 or i==len(groups):
            atomic_json(output/'progress.json',{'state':'running','stage':groups[0][3],'evaluated':i,
                                               'total':len(groups),'updated_utc':now()})
    return rows


def summarize(rows):
    counts = Counter()
    for r in rows:
        counts.update(r['published_shape_with_reference_window'])
    options = {}
    for name in rows[0]['results']:
        examples = [r['results'][name] for r in rows]
        options[name] = {'score':totals([r['score'] for r in examples]),
                         **{key:sum(len(r[key]) for r in examples) for key in ('gained','lost','recovered_complete_misses')}}
    return {'images':len(rows),'physical_images':sum(r['has_physical_field'] for r in rows),
            'images_with_useful_prior_position':sum(bool(r['locations']) for r in rows),
            'locations':sum(len(r['locations']) for r in rows),'reference_window_diagnostic':dict(counts),
            'baseline':totals([r['control'] for r in rows]),'arms':options}


def run(dataset, corpus, physical, review, srs_roots, output):
    cv2.setNumThreads(1)
    archived,missed = read(corpus/'summary.json'), read(review/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(p['test_accessed'] or p['state']!='completed' for p in (archived,missed))
            or archived['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest
            or missed['cases_sha256']!=digest(review/'cases.json')
            or any(archived['rows_sha256'][k]!=digest(corpus/(k+'.json')) for k in ('hold','development'))):
        raise ValueError('仅使用冻结训练、开发和原始磁场资料')
    targets = {(r['uri'],r['reference']) for r in read(review/'cases.json')}
    pool, physical_sources = allocate(physical)
    groups = {}
    for name,split,size in (('hold','train',96),('development','validation',276)):
        data = SegmentationDataset(dataset,'AR',split)
        lookup = {r['uri']:r for r in data.rows}
        rows = read(corpus/(name+'.json'))
        if len(rows)!=size or not {r['uri'] for r in rows}<=lookup.keys():
            raise ValueError('训练留出图或开发范围不符')
        groups[name] = [(data,lookup[r['uri']],r,name) for r in rows]
    code = {name:digest(Path(__file__).with_name(name))
            for name in ('ar_published_shape.py','ar_srs_geometry_audit.py','forecast_srs_availability.py')}
    settings = {'paper':PAPER,'code':code,'manifest_sha256':manifest,'archive_sha256':digest(corpus/'summary.json'),
                'physical_sources':physical_sources,'scales':list(SCALES),'crop_sides':list(WINDOWS),
                'test_accessed':False,'reference_windows_used_for_diagnostic_only':True}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=settings:
        raise ValueError('复现协议有变化')
    atomic_json(plan,settings)
    registry = receipt_map(srs_roots)
    days = sorted({lookup_day(utc(meta['time_utc'])) for data_lane in groups.values() for _,meta,_,_ in data_lane})
    cache = output/'srs'
    cache.mkdir(parents=True,exist_ok=True)
    with ThreadPoolExecutor(max_workers=6) as executor:
        archives = dict(zip(days,executor.map(lambda day:acquire(day,cache,registry),days),strict=True))
    atomic_json(output/'sources.json',{d.isoformat():v[2] for d,v in archives.items()})
    results = {}
    for name, rows in groups.items():
        progress = evaluate(rows,pool,corpus,archives,targets,output)
        atomic_json(output/(name+'.json'),progress)
        results[name] = summarize(progress)
    train,dev = results['hold'],results['development']
    gated = [policy for policy,score in dev['arms'].items()
             if gate(train['baseline'],train['arms'][policy]['score']) and gate(dev['baseline'],score['score'])]
    report = {'state':'completed','results':results,'passed':gated,'test_accessed':False,'deployed':False,
              'updated_utc':now(),'protocol_sha256':digest(plan),
              'files':{name:digest(output/(name+'.json')) for name in (*groups,'sources')}}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','corpus','physical','review','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    parser.add_argument('--srs-roots',required=True,type=Path,nargs='+')
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            result = run(**vars(args))
            print({'passed':result['passed'],'files':result['files']},flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
