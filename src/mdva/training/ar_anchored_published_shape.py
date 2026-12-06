"""Test published magnetic-shape refinement around existing automatic predictions."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import binary_dilation, find_objects, label

from .ar_candidate_consensus import MODELS
from .ar_fits_display_bridge import allocate
from .ar_protected_merge import gate, matched_ids
from .ar_published_shape import published_mask
from .ar_three_view_select import as_mask, prepare
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, exclusive, now, output_path


SIZES = (6,18)
MINIMUM_CHANGE = 4


def pad(window, shape, margin):
    return tuple(slice(max(0,s.start-margin),min(k,s.stop+margin)) for s,k in zip(window,shape,strict=True))


def candidate(anchor, field, margin):
    support = published_mask(field)
    components,count = label(support)
    overlap = np.bincount(components[anchor],minlength=count+1)
    if count==0 or not np.any(overlap[1:]):
        return None
    overlap[0] = 0
    selected = components==int(np.argmax(overlap))
    area = int(anchor.sum())
    if np.count_nonzero(selected&anchor)<.8*area or selected.sum()>3*area:
        return None
    if margin>6:
        y,x = np.nonzero(anchor)
        short = (slice(max(0,int(y.min())-6),min(anchor.shape[0],int(y.max())+7)),
                 slice(max(0,int(x.min())-6),min(anchor.shape[1],int(x.max())+7)))
        small = published_mask(field[short])
        confirmed = np.zeros_like(anchor)
        confirmed[short] = small
        # A wide crop only contributes if the inner and outer scales predict the same structure.
        if np.count_nonzero(selected&confirmed)<.60*np.count_nonzero(selected):
            return None
    changed = np.count_nonzero(selected^anchor)
    return selected if changed>=MINIMUM_CHANGE else None


def refine(base, field, margin):
    result = base.copy()
    anchors,_ = label(base)
    changed = []
    for identity,box in enumerate(find_objects(anchors),1):
        window = pad(box,base.shape,margin)
        old = anchors[window]==identity
        if np.mean(np.isfinite(field[window][old]))<.95:
            continue
        proposal = candidate(old,field[window],margin)
        if proposal is None:
            continue
        outer = pad(window,base.shape,1)
        y,x = [(s.start-o.start,s.stop-o.start) for s,o in zip(window,outer,strict=True)]
        footprint = np.zeros(result[outer].shape,dtype=bool)
        footprint[slice(*y),slice(*x)] = proposal
        if np.any(binary_dilation(footprint)&result[outer]&(anchors[outer]!=identity)):
            continue
        result[window] = (result[window]&~old)|proposal
        changed.append({'component':identity,'old_pixels':int(old.sum()),'new_pixels':int(proposal.sum()),
                        'bounds':[[s.start,s.stop] for s in window]})
    return result,changed


def run(dataset,corpus,physical,paper,output):
    cv2.setNumThreads(1)
    archive,original = read(corpus/'summary.json'),read(paper/'summary.json')
    if (any(p['state']!='completed' or p['test_accessed'] for p in (archive,original))
            or digest(corpus/'protocol.json')!=archive['protocol_sha256']
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or read(paper/'protocol.json')['archive_sha256']!=digest(corpus/'summary.json')
            or any(digest(corpus/(k+'.json'))!=archive['rows_sha256'][k] for k in ('hold','development'))):
        raise ValueError('只能使用旧开发集与已归档训练对照')
    plan = {'code_sha256':digest(__file__),'paper_result_sha256':digest(paper/'summary.json'),
            'paper_algorithm_sha256':digest(Path(__file__).with_name('ar_published_shape.py')),
            'crop_margins':list(SIZES),'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('试验代码或身份变化')
    atomic_json(path,plan)
    pools,sources = allocate(physical)
    if sources!=read(paper/'protocol.json')['physical_sources']:
        raise ValueError('归档原始磁场来源不同')
    out = {}
    for partition,split in (('hold','train'),('development','validation')):
        data = SegmentationDataset(dataset,'AR',split)
        index = {r['uri']:r for r in data.rows}
        held = read(corpus/(partition+'.json'))
        if len(held)!=(96 if partition=='hold' else 276) or not {r['uri'] for r in held}<=index.keys():
            raise ValueError('开发或训练留出名单不一致')
        rows = []
        for i,item in enumerate(held,1):
            metadata = index[item['uri']]
            ref = np.load(data.source(metadata['mask_uri']),allow_pickle=False)
            old = item['scores'][MODELS[0]]
            shapes = prepare(corpus/partition/item['file'],item)
            anchors = as_mask([s for s in shapes if s.view==0])
            if pair_regions(anchors,ref,'AR')!=old:
                raise ValueError('旧开发基线不能复现')
            source = pools[split].get(item['uri'])
            field = validate_field(source) if source is not None else None
            outcomes = {}
            for margin in SIZES:
                candidate_mask,changes = refine(anchors,field,margin) if field is not None else (anchors,[])
                score = pair_regions(candidate_mask,ref,'AR') if changes else old
                if score['candidates']!=old['candidates']:
                    raise ValueError('轮廓替换不能改变候选个数')
                outcomes[str(margin)] = {'score':score,'changes':changes,
                     'gained':sorted(matched_ids(score)-matched_ids(old)),
                     'lost':sorted(matched_ids(old)-matched_ids(score))}
            rows.append({'uri':item['uri'],'date':item['date'],'arms':outcomes,'baseline':old})
            if i%16==0 or i==len(held):
                atomic_json(output/'progress.json',{'state':'running','stage':partition,'evaluated':i,
                                                   'total':len(held),'updated_utc':now()})
        old = totals([r['baseline'] for r in rows])
        scores = {}
        for margin in map(str,SIZES):
            seq = [r['arms'][margin] for r in rows]
            status = totals([r['score'] for r in seq])
            scores[margin] = {'score':status,'passes_gate':gate(old,status),
                             **{k:sum(len(r[k]) for r in seq) for k in ('changes','gained','lost')}}
        atomic_json(output/(partition+'.json'), rows)
        out[partition] = {'baseline':old,'arms':scores,'rows_sha256':digest(output/(partition+'.json'))}
    gate_qualified = []
    for arm,res in out['development']['arms'].items():
        hold_score = out['hold']['arms'][arm]['score']
        hold_baseline = out['hold']['baseline']
        if res['passes_gate'] and hold_score['matched']>=hold_baseline['matched'] and hold_score['unmatched']<=hold_baseline['unmatched']:
            gate_qualified.append(arm)
    result = {'state':'completed','results':out,'passed':gate_qualified,'test_accessed':False,'deployed':False,
              'protocol_sha256':digest(path),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return result


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','corpus','physical','paper','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            report = run(**vars(args))
            print(report['results']['development'],flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
