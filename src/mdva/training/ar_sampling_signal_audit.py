"""Measure display-domain signal attenuation across the fixed AR input resolution."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects

from .ar_protected_merge import matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def contrast(gray, core, ring):
    if not core.any() or np.count_nonzero(ring)<16:
        return None
    origin = np.median(gray[ring])
    return float(np.quantile(np.abs(gray[core].astype(np.float32)-origin),.95))


def measure(original, resized, mask, bounds):
    y,x = bounds
    y0,x0 = max(0,y.start-16),max(0,x.start-16)
    extent = (slice(y0,y.stop+16),slice(x0,x.stop+16))
    core = np.zeros(original[extent].shape,dtype=np.uint8)
    core[y.start-y0:y.stop-y0,x.start-x0:x.stop-x0] = mask
    near = cv2.dilate(core,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(11,11)))
    far = cv2.dilate(core,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(31,31)))
    cy,cx = np.ogrid[y0:y0+core.shape[0],x0:x0+core.shape[1]]
    # The original standardized image includes a white frame beyond the disk.
    inside = np.hypot(cx-511.5,cy-511.5)<447
    ring = (far>0)&(near==0)&inside
    if np.count_nonzero(inside&(core>0))<.9*int(core.sum()):
        return None
    a,b = (contrast(arr[extent],core>0,ring) for arr in (original,resized))
    return {'before_gray_p95':a,'after_gray_p95':b,'retained_fraction':b/a} if a and b is not None else None


def summarize(rows):
    valid = [r['signal'] for r in rows if r['signal']]
    return {'references':len(rows),'inside_and_measured':len(valid),
            'native_contrast_median':float(np.median([r['before_gray_p95'] for r in valid])) if valid else None,
            'retention_median':float(np.median([r['retained_fraction'] for r in valid])) if valid else None,
            'retention_below_half':sum(r['retained_fraction']<.5 for r in valid)}


def run(dataset, phase, archive, missed, output):
    cv2.setNumThreads(1)
    frozen = read(phase/'summary.json')
    source = read(archive/'s42/summary.json')
    cases = read(missed/'summary.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (frozen,source,cases))
            or frozen['parts']['development']['rows_sha256']!=digest(phase/'development.json')
            or source['protocol_sha256']!=digest(archive/'s42/protocol.json')
            or cases['cases_sha256']!=digest(missed/'cases.json')):
        raise ValueError('采样诊断限于冻结开发集与既有权重结果')
    protocol = read(archive/'s42/protocol.json')
    table = protocol['display_luts'][protocol['arms'].index('contrast_stronger')]
    data = SegmentationDataset(dataset,'AR','validation')
    old = {r['uri']:matched_ids(r['baseline']) for r in read(phase/'development.json')}
    misses = {(r['uri'],r['reference']) for r in read(missed/'cases.json')}
    if len(data)!=276 or {r['uri'] for r in data.rows}!=old.keys():
        raise ValueError('只读取原276张开发图像')
    groups = defaultdict(list)
    records = []
    for source in data.rows:
        uri = source['uri']
        with Image.open(data.source(uri)) as raw:
            img = raw.convert('L').point(table)
        original = np.asarray(img)
        resampled = np.asarray(img.resize((512,512),Image.Resampling.BILINEAR)
                              .resize((1024,1024),Image.Resampling.BILINEAR))
        ref = np.load(data.source(source['mask_uri']),allow_pickle=False)
        if original.shape!=ref.shape or resampled.shape!=ref.shape:
            raise ValueError('图像与冻结活动区网格不符')
        for identity,bounds in enumerate(find_objects(ref),1):
            if bounds is None:
                continue
            mask = ref[bounds]==identity
            area = int(np.count_nonzero(mask))
            classes = ['all','baseline_matched' if identity in old[uri] else 'baseline_missed']
            if (uri,identity) in misses:
                classes.append('complete_misses')
            if area<256:
                classes.append('small')
            r = {'uri':uri,'reference':identity,'area':area,'groups':classes,'signal':measure(original,resampled,mask,bounds)}
            records.append(r)
            for name in classes:
                groups[name].append(r)
    if len(records)!=762 or len(groups['complete_misses'])!=24:
        raise ValueError('开发参考数量未复现')
    atomic_json(output/'rows.json',records)
    result = {'state':'completed','groups':{k:summarize(v) for k,v in groups.items()},
              'unmeasured_reasons':dict(Counter('near_limb_or_background' for r in records if not r['signal'])),
              'scope':'Reference boxes are used for diagnostic comparison of display-domain contrast before and after 512 input resampling.',
              'rows_sha256':digest(output/'rows.json'),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','phase','archive','missed','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
