"""Measure registered HMI field inside reproducible AR misses and unmatched candidates."""
import argparse
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import find_objects

from .ar_candidate_field_evidence import training_pool
from .ar_missed_field_audit import field_stats,nearby_controls,summarize
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest,output_path


def run(dataset,candidate,physical,stability,residuals,output):
    frozen,source,errors = [read(p/'summary.json') for p in (candidate,stability,residuals)]
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (frozen,source,errors))
            or read(candidate/'candidate.json')['data_sha256']!=manifest or errors['version_sha256']!=frozen['version_sha256']
            or frozen['rows_sha256']!=digest(candidate/'masks.json') or errors['rows_sha256']!=digest(residuals/'rows.json')
            or source['per_reference_sha256']!=digest(stability/'per-reference.json')):
        raise ValueError('只允许核对已冻结、逐图复现的开发资料')
    pools,receipts = training_pool(physical,manifest)
    sets = defaultdict(list)
    refs = defaultdict(list)
    for r in read(stability/'per-reference.json'):
        refs[r['uri']].append(r)
    misses = {r['uri']:r for r in read(residuals/'rows.json')}
    masks = {r['uri']:r for r in read(candidate/'masks.json')}
    dev = SegmentationDataset(dataset,'AR','validation')
    for row in dev.rows:
        uri = row['uri']
        archive = pools['validation'].get(uri)
        if archive and archive['time_utc']!=row['time_utc']:
            raise ValueError('LOS磁场观测与输入时刻不符')
        field = validate_field(archive) if archive else None
        reference = np.load(dev.source(row['mask_uri']),allow_pickle=False)
        crops = find_objects(reference.astype(np.int32))
        for r in refs[uri]:
            group = None
            if len(r['matched_seeds'])==3:
                group = 'always_matched'
            elif not r['matched_seeds'] and r['original_seed17_condition']=='no_predicted_pixels':
                group = 'persistent_zero'
            if group is not None:
                idx = r['reference']
                box = crops[idx-1]
                values = field_stats(field,reference[box]==idx,box)
                sets[group].append({'uri':uri,'reference':idx,**values})
        entry = masks[uri]
        path = candidate/entry['asset']
        if digest(path)!=entry['mask_sha256']:
            raise ValueError('预测掩膜身份改变')
        with Image.open(path) as image:
            native = np.asarray(image)
        for r in misses[uri]['unmatched']:
            if r['category']=='no_reference_overlap':
                y0,y1,x0,x1 = r['bbox']
                box = np.s_[y0:y1,x0:x1]
                cut = native[box]==r['id']
                if cut.sum()!=r['area'] or np.any(reference[box][cut]):
                    raise ValueError('候选与人工标注的交集未复现')
                sets['unmatched_zero_overlap'].append({'uri':uri,'candidate':r['id'],**field_stats(field,cut,box)})
    if (len(sets['persistent_zero'])!=source['unresolved_by_seed17_original_condition']['no_predicted_pixels']
            or len(sets['unmatched_zero_overlap'])!=errors['unmatched']['no_reference_overlap']):
        raise ValueError('漏检和未匹配案例未被全部核对')
    pairs = nearby_controls(sets['persistent_zero'],sets['always_matched'])
    measured = [p for p in pairs if all(p[k].get('local_p95_gain_gauss') is not None for k in ('miss','control'))]
    atomic_json(output/'cases.json',dict(sets))
    atomic_json(output/'geometry-controls.json',pairs)
    result = {'state':'completed','groups':{k:summarize(v) for k,v in sets.items()},
              'paired':{'pairs':len(pairs),'both_with_local_gain':len(measured),
                        'same_image':sum(r['miss']['uri']==r['control']['uri'] for r in pairs),
                        'median_within_pair_p95_gain_difference_gauss':float(np.median([
                            p['miss']['local_p95_gain_gauss']-p['control']['local_p95_gain_gauss']
                            for p in measured])) if measured else None},
              'source_receipts':receipts,'cases_sha256':digest(output/'cases.json'),
              'controls_sha256':digest(output/'geometry-controls.json'),'test_accessed':False,
              'confirmed_new_ar':0,'verified_physical_backgrounds':0}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','physical','stability','residuals','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
