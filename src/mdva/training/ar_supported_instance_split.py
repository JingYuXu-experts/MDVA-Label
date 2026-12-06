"""Split a frozen overwide AR candidate only around separately reproduced footprints."""

import argparse
from collections import Counter
from itertools import combinations
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import distance_transform_edt, find_objects, label
from skimage.segmentation import watershed
import torch

from .ar_candidate_consensus_guard import load_view_rows, masks_for
from .ar_fragment_candidate import native_candidates
from .ar_protected_merge import gate, matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = {'single_view':1,'repeated_views':2}
SMALLEST_SEED = 48


def marker_options(native, views):
    """Get observer-specific pairs that are contained in one original component."""
    result = {}
    for image in views:
        secondary,_ = label(image)
        areas = np.bincount(secondary.ravel())
        for identity,box in enumerate(find_objects(native),1):
            parent = native[box]==identity
            tile = secondary[box]
            area = int(parent.sum())
            ids,intersections = np.unique(tile[parent],return_counts=True)
            accepted = [s for s,h in zip(ids,intersections,strict=True) if s
                        and h>=max(SMALLEST_SEED,.12*area) and h>=.85*areas[s]]
            if len(accepted)==2:
                marks = [(tile==s)&parent for s in accepted]
                if sum(int(m.sum()) for m in marks)>=.65*area:
                    result.setdefault(identity,[]).append(marks)
    return result


def overlap(a,b):
    return (a&b).sum()/max(1,(a|b).sum())


def agree(options, minimum_views):
    if len(options)<minimum_views:
        return None
    if minimum_views==1:
        return max(options,key=lambda pair:sum(np.count_nonzero(m) for m in pair))
    patterns = []
    for a,b in combinations(options,2):
        for other in (b,b[::-1]):
            same = min(overlap(left,right) for left,right in zip(a,other,strict=True))
            if same>=.55 and all((left&right).sum()>=SMALLEST_SEED for left,right in zip(a,other,strict=True)):
                patterns.append((same,[left&right for left,right in zip(a,other,strict=True)]))
    return max(patterns,key=lambda item:item[0])[1] if patterns else None


def partition(parent, markers):
    seeds = markers[0].astype(np.uint8) + 2*markers[1].astype(np.uint8)
    if seeds.max()!=2 or any(label(m)[1]!=1 for m in markers):
        return None
    distance = distance_transform_edt(np.pad(parent,1))[1:-1,1:-1]
    raw = watershed(-distance,seeds,mask=parent,connectivity=1,watershed_line=True)
    pieces = np.bincount(raw.ravel(),minlength=3)[1:]
    kept = raw>0
    if (pieces.min()<max(64,.12*parent.sum()) or kept.sum()<.96*parent.sum() or label(kept)[1]!=2):
        return None
    return kept


def check(native, views, reference, baseline, arms):
    if pair_regions(native>0,reference,'AR')!=baseline:
        raise ValueError('基础掩膜与逐图冻结结果不一致')
    possibilities = marker_options(native,views)
    by_id = find_objects(native)
    before = matched_ids(baseline)
    results = {}
    for name in arms:
        revised = native>0
        changes = []
        for identity,options in possibilities.items():
            seeds = agree(options,ARMS[name])
            if seeds is None:
                continue
            box = by_id[identity-1]
            parent = native[box]==identity
            retained = partition(parent,seeds)
            if retained is None:
                continue
            revised[box] &= ~parent | retained
            changes.append({'candidate':identity,'parent_area':int(parent.sum()),
                            'cut_pixels':int(parent.sum()-retained.sum()),'views_with_pair':len(options)})
        score = pair_regions(revised,reference,'AR') if changes else baseline
        if score['candidates']!=baseline['candidates']+len(changes):
            raise ValueError('拆分造成候选额外变化')
        after = matched_ids(score)
        results[name] = {'score':score,'gained':sorted(after-before),'lost':sorted(before-after),'changes':changes}
    return results


def summarize(rows, names):
    original = totals([r['baseline'] for r in rows])
    arms = {}
    for name in names:
        current = [r['arms'][name] for r in rows]
        result = totals([r['score'] for r in current])
        lost = sum(len(z['lost']) for z in current)
        arms[name] = {'score':result,'gained':sum(len(z['gained']) for z in current),'lost':lost,
                      'splits':sum(len(z['changes']) for z in current),'qualified':not lost and gate(original,result)}
    return {'images':len(rows),'baseline':original,'arms':arms}


def run(dataset, candidate, transfer, corpus, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    version, receipt = read(candidate/'candidate.json'), read(candidate/'summary.json')
    base_report, views = read(transfer/'summary.json'), read(corpus/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (version,receipt,base_report,views)) or version['data_sha256']!=manifest
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest
            or version['source_sha256']!=digest(transfer/'summary.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or views['protocol_sha256']!=digest(corpus/'protocol.json')
            or base_report['development_sha256']!=digest(transfer/'development.json')):
        raise ValueError('拆分需使用冻结原候选和三套权重归档')
    record = {'code_sha256':digest(__file__),'baseline_sha256':version['source_sha256'],
              'candidate_sha256':receipt['version_sha256'],'mentor_sha256':digest(corpus/'summary.json'),
              'hold_sha256':digest(transfer/'hold.json'),'arms':ARMS,'seed_minimum_pixels':SMALLEST_SEED,
              'selection':'Require established no-loss gate on original 96 frozen training-hold images before development transfer.',
              'test_accessed':False,'deployed':False}
    reg = output/'protocol.json'
    if reg.exists() and read(reg)!=record:
        raise ValueError('拆分规则已冻结')
    atomic_json(reg,record)
    sha = digest(reg)
    manifests = {r['uri']:r for r in read(candidate/'masks.json')}
    model,card = load_model(package,device='cpu')
    aux,_ = load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('磁图模型身份不同')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))

    def replay(part, selected):
        data = SegmentationDataset(dataset,'AR','train' if part=='hold' else 'validation')
        lookup = {r['uri']:r for r in data.rows}
        old = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/f'{part}.json')}
        if (len(old)!=(96 if part=='hold' else 276) or not set(old)<=set(lookup)
                or totals(list(old.values()))!=base_report[part]['arms']['with_short_fallback']['score']):
            raise ValueError('留出／开发名单已经变化')
        archive_rows = load_view_rows(corpus,views,part,old)
        checks = []
        limits = Resources()
        for i,(uri,before) in enumerate(old.items(),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('拆分验证已在图像边界暂停')
            path = output/part/f'{i:03}.json'
            row = read(path)
            if row is None:
                if part=='hold':
                    with Image.open(data.source(uri)) as im:
                        native,_ = native_candidates(im,model,aux,version['display_lut'],card['config']['size'],'cuda')
                else:
                    entry = manifests[uri]
                    before_path = candidate/entry['asset']
                    if digest(before_path)!=entry['mask_sha256']:
                        raise ValueError('原尺寸掩膜变化')
                    with Image.open(before_path) as im:
                        native = np.asarray(im)
                ref = np.load(data.source(lookup[uri]['mask_uri']),allow_pickle=False)
                result = check(native,masks_for(corpus,part,archive_rows[uri]),ref,before,selected)
                row = {'uri':uri,'protocol_sha256':sha,'baseline':before,'arms':result}
                atomic_json(path,row)
            if row['uri']!=uri or row['protocol_sha256']!=sha or set(row['arms'])!=set(selected):
                raise ValueError('逐图缓存版本不一致')
            checks.append(row)
            if i%8==0 or i==len(old):
                atomic_json(output/'progress.json',{'state':'evaluating','part':part,'processed':i,'total':len(old),
                    'resource':limits.sample() if part=='hold' else None})
        atomic_json(output/f'{part}.json',checks)
        return summarize(checks,selected)

    with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        model,aux = model.cuda().eval(),aux.cuda().eval()
        hold = replay('hold',ARMS)
    del model,aux
    selected = [name for name in ARMS if hold['arms'][name]['qualified']]
    atomic_json(output/'hold-selection.json',{'selected':selected,**hold})
    dev = replay('development',selected) if selected else None
    score = {'state':'completed','hold':hold,'development':dev,'selected':selected,'test_accessed':False,'deployed':False,
             'protocol_sha256':sha,'hold_sha256':digest(output/'hold.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',score)
    atomic_json(output/'progress.json',{'state':'completed'})
    return score


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','corpus','package','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            run(**vars(args))
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc)})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
