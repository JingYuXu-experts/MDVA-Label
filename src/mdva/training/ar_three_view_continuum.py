"""Measure co-located continuum contrast for the frozen AR review cohort."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from statistics import median

import numpy as np
from scipy.ndimage import binary_dilation, gaussian_filter

from .ar_continuum_geometry import frame, read_native
from .ar_fits_display_bridge import allocate
from .ar_three_view_anchor import resolve
from .ar_three_view_evidence_policy import component_identity
from .ar_three_view_select import conflicts, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def local_measure(continuum,field,component):
    radius,cx,cy = frame(continuum)
    y0,y1,x0,x1 = component.box
    top,bottom,left,right = max(0,y0-32),min(1024,y1+32),max(0,x0-32),min(1024,x1+32)
    y,x = np.mgrid[top:bottom,left:right]
    disk = np.hypot(x-511.5-cx,y-511.5-cy)<radius-5
    raster = continuum[top:bottom,left:right].astype(np.float32)
    usable = np.zeros(raster.shape,dtype=bool)
    usable[y0-top:y1-top,x0-left:x1-left] = component.patch
    if np.count_nonzero(usable&disk)<.95*component.area:
        return {'state':'limb_or_background_uncertain'}
    smoothed = gaussian_filter(raster*disk,8)/np.maximum(gaussian_filter(disk.astype(float),8),1e-6)
    local_dark = smoothed-raster
    ring = binary_dilation(usable,iterations=12) & ~binary_dilation(usable,iterations=3) & disk
    if np.count_nonzero(ring)<64:
        return {'state':'insufficient_local_background'}
    core = usable & disk
    result = {'state':'contrast_measured','p95_candidate_darkening_gray':float(np.quantile(local_dark[core],.95)),
              'p95_local_background_darkening_gray':float(np.quantile(local_dark[ring],.95)),
              'magnetic_absolute_darkening_corr':None}
    if field is not None:
        patch = field[top:bottom,left:right]
        valid = core & np.isfinite(patch)
        if valid.sum()>=64:
            a,b = np.abs(patch[valid]),local_dark[valid]
            if min(a.std(),b.std())>1e-6:
                result['magnetic_absolute_darkening_corr'] = float(np.corrcoef(a,b)[0,1])
    return result


def run(dataset,corpus,audit,physical,output):
    output = output_path(output,dataset)
    report,cohort = read(audit/'summary.json'),read(corpus/'summary.json')
    if (report['test_accessed'] or cohort['test_accessed'] or report['state']!='completed'
            or report['cases_sha256']!=digest(audit/'cases.json')
            or cohort['rows_sha256']['development']!=digest(corpus/'development.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('图像、候选或观测核验材料身份变化')
    output.mkdir(parents=True,exist_ok=True)
    pools,_ = allocate(physical)
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    geometry = {r['uri']:r for r in read(corpus/'development.json')}
    rows = []
    for r in read(audit/'cases.json'):
        evidence = r['continuum']
        uri = r['uri']
        if uri not in known:
            raise ValueError('只允许旧开发图')
        result = {'state':'continuum_geometry_unverified'}
        if evidence['state']=='supported_display_pair':
            path = data.source(evidence['uri'])
            if digest(path)!=evidence['sha256'] or evidence['utc']!=known[uri]['time_utc']:
                raise ValueError('连续谱观测标识变化')
            candidates = prepare(corpus/'development'/geometry[uri]['file'],geometry[uri])
            chosen,_ = resolve(candidates,True)
            anchors = [c for c in candidates if c.view==0]
            identity = r['view_index'],tuple(r['native_bbox']),r['area_pixels']
            component, = (c for c in chosen if component_identity(c)==identity
                          and not any(conflicts(c,a) for a in anchors))
            source = pools['validation'].get(uri)
            field = None
            if source:
                raw = source['folder']/'aligned-los.npy'
                if r['registered_field_sha256']!=source['array_sha256'] or digest(raw)!=source['array_sha256']:
                    raise ValueError('当前磁场图与冻结候选来源不一致')
                field = np.load(raw,allow_pickle=False)
            result = local_measure(read_native(path),field,component)
        rows.append({'case_id':r['case_id'],'uri':uri,'review_state':r['review_state'],**result})
    atomic_json(output/'rows.json',rows)
    counts = {}
    for state in {row['review_state'] for row in rows}:
        group = [r for r in rows if r['review_state']==state]
        contrasts = [r['p95_candidate_darkening_gray']-r['p95_local_background_darkening_gray']
                     for r in group if r['state']=='contrast_measured']
        scores = [r['magnetic_absolute_darkening_corr'] for r in group if r.get('magnetic_absolute_darkening_corr') is not None]
        counts[state] = {'states':dict(Counter(r['state'] for r in group)),'local_excess_gray_median':median(contrasts) if contrasts else None,
                         'correlation_count':len(scores),'median_abs_field_to_dark':median(scores) if scores else None}
    value = {'state':'completed','groups':counts,'audit_sha256':digest(audit/'summary.json'),
             'rows_sha256':digest(output/'rows.json'),'source_code_sha256':digest(__file__),
             'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',value)
    return value


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','audit','physical','output'):
        p.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(p.parse_args())),flush=True)
