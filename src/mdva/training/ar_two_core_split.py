"""Screen a narrow-neck split on training hold before evaluating development."""
import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import distance_transform_edt,find_objects,label
from skimage.segmentation import watershed
import torch

from .ar_fragment_candidate import native_candidates
from .ar_protected_merge import gate,matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import totals,pair_regions
from .runtime import configure_environment,digest,exclusive,output_path


def separate(native):
    result = native>0
    changes = []
    for i,box in enumerate(find_objects(native),1):
        if box is None:
            continue
        cut = native[box]==i
        if cut.sum()<256:
            continue
        distances = distance_transform_edt(np.pad(cut,1))[1:-1,1:-1]
        # Two distinct interior cores survive erosion to half the largest local radius.
        marks,n = label(distances>=.5*distances.max())
        if n!=2 or np.bincount(marks.ravel())[1:].min()<32:
            continue
        split = watershed(-distances,marks,mask=cut,connectivity=1,watershed_line=True)
        parts = np.bincount(split.ravel(),minlength=3)[1:]
        if parts.min()<96 or parts.min()<.15*cut.sum() or label(split>0)[1]!=2:
            continue
        result[box] &= ~(cut&(split==0))
        changes.append(i)
    return result,changes


def check(native,reference,baseline):
    if pair_regions(native>0,reference,'AR')!=baseline:
        raise ValueError('冻结原生候选无法逐图复现')
    revised,changed = separate(native)
    score = pair_regions(revised,reference,'AR') if changed else baseline
    if score['candidates']!=baseline['candidates']+len(changed):
        raise ValueError('分割影响了其他候选')
    a,b = matched_ids(baseline),matched_ids(score)
    return {'score':score,'gained':sorted(b-a),'lost':sorted(a-b),'split_candidates':changed}


def run(dataset,candidate,package,transfer,output):
    configure_environment()
    cv2.setNumThreads(1)
    version = read(candidate/'candidate.json')
    receipt = read(candidate/'summary.json')
    prior = read(transfer/'summary.json')
    if (any(r['test_accessed'] for r in (version,receipt,prior)) or version['source_sha256']!=digest(transfer/'summary.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json') or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors') or receipt['rows_sha256']!=digest(candidate/'masks.json')):
        raise ValueError('须复用冻结的研究候选')
    plan = {'code_sha256':digest(__file__),'source_sha256':receipt['version_sha256'],'hold_sha256':digest(transfer/'hold.json'),
            'development_criteria':'At least one recovered, zero lost, unmatched nonincreasing on hold.',
            'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('双核心分割规则已改变')
    atomic_json(path,plan)
    frozen = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'hold.json')}
    data = SegmentationDataset(dataset,'AR','train')
    index = {r['uri']:r for r in data.rows}
    base,card = load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256'] or len(frozen)!=96 or totals(list(frozen.values()))!=prior['hold']['arms']['with_short_fallback']['score']:
        raise ValueError('留出图或锚点模型改变')
    aux,_ = load_model(package,device='cpu')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    rows = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux = base.cuda().eval(),aux.cuda().eval()
        for uri,baseline in frozen.items():
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停留出检查')
            with Image.open(data.source(uri)) as image:
                native,_ = native_candidates(image,base,aux,version['display_lut'],card['config']['size'],'cuda')
            ref = np.load(data.source(index[uri]['mask_uri']),allow_pickle=False)
            rows.append({'uri':uri,'baseline':baseline,**check(native,ref,baseline)})

    def summarize(items):
        return {'baseline':totals([r['baseline'] for r in items]),'result':totals([r['score'] for r in items]),
                'gained':sum(len(r['gained']) for r in items),'lost':sum(len(r['lost']) for r in items),
                'splits':sum(len(r['split_candidates']) for r in items)}

    held = summarize(rows)
    atomic_json(output/'hold.json',rows)
    passed = held['gained']>0 and held['lost']==0 and held['result']['unmatched']<=held['baseline']['unmatched']
    report = {'state':'completed','hold':held,'hold_passed':passed,'development':None,'test_accessed':False,'deployed':False}
    if passed:
        manifest = {r['uri']:r for r in read(candidate/'masks.json')}
        dev = SegmentationDataset(dataset,'AR','validation')
        raw = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'development.json')}
        items = []
        for r in dev.rows:
            uri = r['uri']
            loc = candidate/manifest[uri]['asset']
            if digest(loc)!=manifest[uri]['mask_sha256']:
                raise ValueError('原生掩膜身份变化')
            with Image.open(loc) as image:
                native = np.asarray(image)
            ref = np.load(dev.source(r['mask_uri']),allow_pickle=False)
            items.append({'uri':uri,'baseline':raw[uri],**check(native,ref,raw[uri])})
        atomic_json(output/'development.json',items)
        report['development'] = summarize(items)
        report['passes_gate'] = gate(report['development']['baseline'],report['development']['result']) and not report['development']['lost']
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','package','transfer','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
