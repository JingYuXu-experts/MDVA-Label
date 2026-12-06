"""Diagnose remaining errors from the actual reloaded native AR candidate masks."""
import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import find_objects

from .ar_protected_candidate_audit import classify
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, now, output_path


def overlap_table(native,ref,score):
    ids,source,areas = np.unique(ref,return_inverse=True,return_counts=True)
    if ids[0]!=0:
        raise ValueError('参考缺少日面外的背景编号')
    n,levels = int(native.max()),len(ids)
    hits = np.bincount(native.ravel().astype(np.int64)*levels+source.ravel(),
                       minlength=(n+1)*levels).reshape(n+1,levels)
    candidates = []
    for i,(y,x) in enumerate(find_objects(native),1):
        candidates.append({'area':int(hits[i].sum()),'hits':hits[i,1:].tolist(),
                           'bbox':[y.start,y.stop,x.start,x.stop]})
    return {'reference_ids':ids[1:].tolist(),'reference_areas':areas[1:].tolist(),'baseline':score,
            'candidates':candidates}


def run(dataset,candidate,trial,output):
    receipt = read(candidate/'summary.json')
    version = read(candidate/'candidate.json')
    parent = read(trial/'summary.json')
    if (any(r['test_accessed'] for r in (receipt,version,parent))
            or version['source_sha256']!=digest(trial/'summary.json') or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or parent['development_sha256']!=digest(trial/'development.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json')):
        raise ValueError('导出候选和原始数据不是同一轮')
    data = SegmentationDataset(dataset,'AR','validation')
    index = {r['uri']:r for r in data.rows}
    scores = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(trial/'development.json')}
    extra,misses,splits = Counter(),Counter(),Counter()
    rows = []
    for row in read(candidate/'masks.json'):
        image = candidate/row['asset']
        if digest(image)!=row['mask_sha256']:
            raise ValueError('原尺寸候选掩膜发生变化')
        with Image.open(image) as img:
            native = np.asarray(img)
        uri = row['uri']
        ref = np.load(data.source(index[uri]['mask_uri']),allow_pickle=False)
        score = scores[uri]
        table = overlap_table(native,ref,score)
        candidates,remaining = classify(table)
        if len(candidates)!=score['unmatched'] or len(remaining)!=score['unmatched_references']:
            raise ValueError('错误分型不能对齐到实际逐图成绩')
        for r in remaining:
            if r['category']!='candidate_coverage_under_50':
                continue
            j = table['reference_ids'].index(r['reference'])
            full = [c for c in table['candidates'] if 4*c['hits'][j]>=3*r['area']]
            # Are at least 75% of two labeled regions contained in one candidate?
            shares = any(any(k!=j and 4*h>=3*table['reference_areas'][k]
                             for k,h in enumerate(c['hits'])) for c in full)
            r['shares_candidate_with_another_75pct_reference'] = shares
            splits['includes_two_references' if shares else 'single_reference_overwide']+=1
        misses.update(r['category'] for r in remaining)
        extra.update(r['category'] for r in candidates)
        rows.append({'uri':uri,'date':row['date'],'misses':remaining,'unmatched':candidates})
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','images':len(rows),'misses':dict(misses),'unmatched':dict(extra),
              'too_wide_details':dict(splits),'rows_sha256':digest(output/'rows.json'),
              'version_sha256':receipt['version_sha256'],'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','trial','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
