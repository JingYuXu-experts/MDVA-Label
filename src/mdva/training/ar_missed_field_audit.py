"""Compare calibrated HMI field evidence in missed development regions and controls."""

from __future__ import annotations

import argparse
from collections import Counter
from math import log2
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import find_objects, label

from .ar_candidate_consensus import MODELS, probability, regions
from .ar_fits_display_bridge import allocate
from .ar_hmi_registration import DISPLAY_RADIUS, SIZE
from .ar_protected_merge import RADIUS
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import digest, now, output_path


FIELD_LEVELS = (50, 100, 200)
MIN_FINITE = .95
MIN_FRACTION = .05
MAX_AREA_RATIO = 2
MAX_RADIUS_DELTA = .10
SURROUND_INNER = 4
SURROUND_OUTER = 16


def with_surround(field, mask, bounds):
    # Offset from the region itself instead of its bounding-box edge.
    y, x = bounds
    y0, x0 = max(0,y.start-SURROUND_OUTER),max(0,x.start-SURROUND_OUTER)
    patch = field[y0:y.stop+SURROUND_OUTER,x0:x.stop+SURROUND_OUTER]
    stencil = np.zeros(patch.shape,dtype=np.uint8)
    stump = np.s_[y.start-y0:y.stop-y0,x.start-x0:x.stop-x0]
    stencil[stump] = mask
    inner = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*SURROUND_INNER+1,)*2)
    outer = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*SURROUND_OUTER+1,)*2)
    surround = (cv2.dilate(stencil,outer)>0) & (cv2.dilate(stencil,inner)==0)
    values = patch[surround]
    values = np.abs(values[np.isfinite(values)])
    if not len(values) or len(values)<MIN_FINITE*int(surround.sum()):
        return None
    return float(np.quantile(values,.95))


def field_stats(field, mask, bounds):
    y, x = np.nonzero(mask)
    radius = np.hypot(x.mean()+bounds[1].start-(SIZE-1)/2,
                      y.mean()+bounds[0].start-(SIZE-1)/2)/DISPLAY_RADIUS
    result = {'area':len(y), 'radius_fraction':float(radius)}
    if field is None:
        return {**result, 'state':'no_registered_field'}
    pixels = field[bounds][mask]
    values = pixels[np.isfinite(pixels)]
    result['finite_fraction'] = len(values)/len(pixels)
    if result['finite_fraction'] < MIN_FINITE:
        return {**result, 'state':'insufficient_finite_pixels'}
    core = float(np.quantile(np.abs(values), .95))
    surround = with_surround(field,mask,bounds)
    return {**result, 'state':'measured', 'absolute_p95_gauss':core, 'surround_p95_gauss':surround,
            'local_p95_gain_gauss':core-surround if surround is not None else None,
            'fractions':{str(level):{'positive':float(np.mean(values>=level)),
                                      'negative':float(np.mean(values<=-level))} for level in FIELD_LEVELS}}


def proxy(row, level):
    signs = row['fractions'][str(level)].values()
    return {'either_sign':max(signs)>=MIN_FRACTION, 'both_signs':min(signs)>=MIN_FRACTION}


def summarize(rows):
    measured = [r for r in rows if r['state']=='measured']
    gains = [r['local_p95_gain_gauss'] for r in measured if r['local_p95_gain_gauss'] is not None]
    return {'count':len(rows), 'states':dict(Counter(r['state'] for r in rows)),
            'median_abs_p95_gauss':float(np.median([r['absolute_p95_gauss'] for r in measured])) if measured else None,
            'local_surround':{'measured':len(gains),'median_p95_gain_gauss':float(np.median(gains)) if gains else None,
                              'gain_at_least_50_gauss':sum(v>=50 for v in gains)},
            'proxy_counts':{str(level):{name:sum(proxy(r,level)[name] for r in measured)
                                        for name in ('either_sign','both_signs')} for level in FIELD_LEVELS}}


def nearby_controls(misses, controls):
    """Match geometry without looking at the field; keep controls unique."""
    choices = {}
    for i, miss in enumerate(misses):
        eligible = []
        for j, control in enumerate(controls):
            area = abs(log2(control['area']/miss['area']))
            radius = abs(control['radius_fraction']-miss['radius_fraction'])
            if area<=log2(MAX_AREA_RATIO) and radius<=MAX_RADIUS_DELTA:
                eligible.append((control['uri']!=miss['uri'], area+radius/MAX_RADIUS_DELTA, j))
        choices[i] = sorted(eligible)
    used, pairs = set(), []
    for i in sorted(choices, key=lambda i:(len(choices[i]),i)):
        j = next((j for _,_,j in choices[i] if j not in used),None)
        if j is not None:
            used.add(j)
            pairs.append({'miss':misses[i], 'control':controls[j]})
    return pairs


def run(dataset, diagnostic, extent, joint, archive, output):
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    identity = read(diagnostic/'identity.json')
    previous, misses = read(extent/'summary.json'), read(joint/'summary.json')
    if (any(r['test_accessed'] for r in (identity,previous,misses))
            or previous['rows_sha256']!=digest(extent/'rows.json') or misses['rows_sha256']!=digest(joint/'rows.json')):
        raise ValueError('仅允许身份可核验的旧开发记录')
    pools, receipts = allocate(archive)
    index = diagnostic/'case-index.json'
    model = MODELS[0]
    checkpoint = next(r['checkpoint_sha256'] for r in identity['checkpoints'] if r['id']==model)
    records = {r['uri']:r for r in read(index) if r['run_id']==model and r['split']==r['diagnostic_subset']=='validation'}
    data = SegmentationDataset(dataset,'AR','validation')
    locked = {r['uri']:r['thresholds']['0.4']['score'] for r in read(extent/'rows.json')}
    targets = {(r['uri'],r['reference_id']):r for r in read(joint/'rows.json') if r['reason']=='no_overlap'}
    if len(targets)!=56 or len(data)!=276 or not {r['uri'] for r in data.rows}==records.keys()==locked.keys():
        raise ValueError('开发样本或漏检目标清单不同')
    protocol = {'code_sha256':digest(__file__), 'manifest_sha256':digest(dataset/'manifest-hashes.json'),
                'index_sha256':digest(index), 'checkpoint_sha256':checkpoint, 'archive_receipts':receipts,
                'baseline_rows_sha256':previous['rows_sha256'],'joint_missed_rows_sha256':misses['rows_sha256'],
                'proxy_field_levels_gauss':list(FIELD_LEVELS), 'minimum_fraction_per_counted_sign':MIN_FRACTION,
                'minimum_finite_fraction':MIN_FINITE, 'maximum_control_area_ratio':MAX_AREA_RATIO,
                'surround_offsets_pixels':[SURROUND_INNER,SURROUND_OUTER],
                'maximum_control_radius_delta':MAX_RADIUS_DELTA, 'test_accessed':False, 'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('诊断协议身份改变，使用新版本')
    atomic_json(plan,protocol)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    groups = {'misses':[], 'matched_references':[], 'outside_candidates':[]}
    evaluated, joined = [], 0
    for item in data.rows:
        uri = item['uri']
        field, source = None, pools['validation'].get(uri)
        if source is not None:
            path = source['folder']/'aligned-los.npy'
            if source['units']!='Gauss' or source['field']!='B_LOS' or source['quality']!=0 or digest(path)!=source['array_sha256']:
                raise ValueError('磁图质量、单位或缓存身份无效')
            field = np.load(path,allow_pickle=False)
            if field.shape!=(SIZE,SIZE):
                raise ValueError('磁图网格无效')
            joined += 1
        p = probability(diagnostic, records[uri], checkpoint, item['mask_uri'])
        prediction = regions(p,kernel)
        reference = np.load(data.source(item['mask_uri']),allow_pickle=False)
        if pair_regions(prediction,reference,'AR')!=locked[uri]:
            raise ValueError('已冻结基线与现有推理结果不同')
        identity_row = {'uri':uri, 'date':item['date'], 'field_sha256':source['array_sha256'] if source else None}
        ids = {r['reference'] for r in locked[uri]['matching_regions']}
        active = set(np.unique(reference))-{0}
        for ref_id in sorted(active):
            target = targets.get((uri,ref_id))
            if target is None and ref_id not in ids:
                continue
            binary = reference==ref_id
            bounds = tuple(slice(int(axis.min()),int(axis.max())+1) for axis in np.nonzero(binary))
            region = {**identity_row, 'region_id':int(ref_id), **field_stats(field,binary[bounds],bounds)}
            if target is not None:
                if np.any(prediction & binary) or ref_id in ids or region['area']!=target['area']:
                    raise ValueError('目标漏检与冻结基线不一致')
                groups['misses'].append(region)
            else:
                groups['matched_references'].append(region)
        components,_ = label(prediction)
        for i,bounds in enumerate(find_objects(components),1):
            binary = components[bounds]==i
            if not np.any(reference[bounds][binary]):
                groups['outside_candidates'].append({**identity_row, 'region_id':i, **field_stats(field,binary,bounds)})
        evaluated.append(uri)
    if len(groups['misses'])!=len(targets) or len(groups['matched_references'])!=522:
        raise ValueError('漏检或对照未全部覆盖')
    observed = {name:[r for r in rows if r['state']=='measured'] for name,rows in groups.items()}
    matched = nearby_controls(observed['misses'],observed['matched_references'])
    outside = nearby_controls(observed['misses'],observed['outside_candidates'])
    pair_sets = {'found_controls':matched, 'outside_controls':outside}
    paired = {name:{'pairs':len(pairs), **{key:summarize([r[key] for r in pairs]) for key in ('miss','control')}}
              for name,pairs in pair_sets.items()}
    atomic_json(output/'rows.json',{'groups':groups,'pairs':pair_sets,'images':evaluated})
    summary = {'state':'completed','images':len(evaluated),'images_with_registered_field':joined,
               'groups':{name:summarize(rows) for name,rows in groups.items()},'paired':paired,
               'scope':'Descriptive development audit on reference geometry. Proxies do not infer an active region or independent corroboration.',
               'test_accessed':False, 'deployed':False,'protocol_sha256':digest(plan),
               'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','extent','joint','archive','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
