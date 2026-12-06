"""Compare the high-recall pixel operating points before component construction."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_instance_guard import components, protect
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_seeded_extent import seeded_growth
from .ar_three_view_select import as_mask
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_baseline
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint

SEEDS = (.55,.60,.65,.70,.75,.80)
WAYS = ('retain_candidate','rebuild_mask','guarded')


def choices(values, kernel, thresholds=SEEDS):
    """Evaluate stronger core requirements with or without preserving the low-score outline."""
    base = regions(values,kernel)
    connected,count = label(base)
    peak = np.zeros(count+1,dtype=values.dtype)
    np.maximum.at(peak,connected[base],values[base])
    scores = {}
    for threshold in thresholds:
        keep = peak>=threshold
        keep[0] = False
        original = base&keep[connected]
        seeds = (values>=threshold).astype(np.uint8)
        bridges = (seeds | cv2.morphologyEx(seeds,cv2.MORPH_CLOSE,kernel))>0
        outer = (cv2.dilate(bridges.astype(np.uint8),kernel)>0)&(values>=threshold-.10)
        stable = seeded_growth(bridges,outer)
        scores[threshold] = original,stable
    return count,scores


def evaluate(target, original, fields, kernel, options):
    base = regions(original,kernel)
    previous = pair_regions(base,target,'AR') if target is not None else None
    anchors = components(base)
    raw_count, variants = choices(fields,kernel,sorted({cut for cut,_ in options}))
    outputs = {}
    for threshold,way in options:
        filter_mask,rebuild = variants[threshold]
        if way=='retain_candidate':
            after = filter_mask
        elif way=='rebuild_mask':
            after = rebuild
        else:
            accepted,_ = protect(anchors,components(rebuild),original,extra=True)
            after = as_mask(accepted)
        key = f'{way}:{threshold:.2f}'
        if target is None:
            outputs[key] = int(label(after)[1])
        else:
            score = pair_regions(after,target,'AR')
            before,found = matched_ids(previous),matched_ids(score)
            outputs[key] = {'score':score,'gained':sorted(found-before),'lost':sorted(before-found),
                            'candidate_reduction_from_raw':int(raw_count)-score['candidates']}
    return previous,outputs


def tally(rows):
    outcomes = {}
    for label in rows[0]['arms']:
        cases = [r['arms'][label] for r in rows]
        outcomes[label] = {'score':totals([r['score'] for r in cases]),
                           **{k:sum(len(r[k]) for r in cases) for k in ('gained','lost')}}
    return outcomes


@torch.inference_mode()
def run(dataset,experiment,training,corpus,archive,package,guard,output):
    configure_environment()
    cv2.setNumThreads(1)
    received = read(training/'summary.json')
    guide = read(training/'protocol.json')
    base_info = read(archive/'s42/protocol.json')
    archived = read(corpus/'summary.json')
    screen = read(archive/'quiet/summary.json')
    comparator = read(guard/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(v['test_accessed'] for v in (received,guide,base_info,archived,screen,comparator))
            or any(v['state']!='completed' for v in (received,archived,screen,comparator))
            or guide['manifest_sha256']!=manifest or base_info['manifest_sha256']!=manifest
            or received['protocol_sha256']!=digest(training/'protocol.json')
            or archived['protocol_sha256']!=digest(corpus/'protocol.json')
            or screen['rows_sha256']!=digest(archive/'quiet/rows.json')
            or any(archived['rows_sha256'][s]!=digest(corpus/(s+'.json')) for s in ('hold','development'))):
        raise ValueError('只允许运行此前冻结的留出图、开发图与历史筛查')
    original_path = run_folder(experiment,MODELS[0])/'best.pt'
    checkpoint = training/'instance_coverage/last.pt'
    if (digest(original_path)!=base_info['checkpoint_sha256']
            or digest(checkpoint)!=received['results']['instance_coverage']['development']['checkpoint_sha256']):
        raise ValueError('训练权重不一致')
    plan = {'code_sha256':digest(__file__),'development_source_sha256':digest(corpus/'summary.json'),
            'training_source_sha256':digest(training/'summary.json'),'seeds':list(SEEDS),'ways':list(WAYS),
            'quiet_sha256':digest(archive/'quiet/summary.json'),'guard_sha256':digest(guard/'summary.json'),
            'threshold_policy':'Choose from training hold before processing development. No development search.',
            'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('门槛复算协议变化')
    atomic_json(path,plan)
    torch.cuda.set_per_process_memory_fraction(.73)
    old,spec,state = load_baseline(experiment,MODELS[0],dataset)
    del state
    model,card = load_model(package,device='cpu')
    state = load_checkpoint(checkpoint)
    if (state['identity']!=read(checkpoint.parent/'identity.json') or state['epoch']!=guide['epochs']
            or card['weights_sha256']!=guide['weights_sha256']):
        raise ValueError('逐活动区权重身份无法核对')
    model.load_state_dict(state['model'])
    del state
    model = model.cuda().eval()
    lut = base_info['display_luts'][base_info['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    limits = Resources()
    options = [(cut,arm) for cut in SEEDS for arm in WAYS]

    def arrays(data,row):
        with Image.open(data.source(row['uri'])) as file:
            gray = file.convert('L').point(lut)
        p,q = [predict(m,gray,size,'cuda') for m,size in ((old,spec['config']['size']),(model,card['config']['size']))]
        return p,q

    def batch(part,split,specs):
        data = SegmentationDataset(dataset,'AR',split)
        index = {r['uri']:r for r in data.rows}
        expected = read(corpus/(part+'.json'))
        if len(expected)!=(96 if part=='hold' else 276):
            raise ValueError('评估范围变动')
        result = []
        for i,row in enumerate(expected,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('候选复算已暂停')
            item = index[row['uri']]
            ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
            p,q = arrays(data,item)
            control,arms = evaluate(ref,p,q,kernel,specs)
            if control!=row['scores'][MODELS[0]]:
                raise ValueError('固定增强图逐图结果无法复现')
            result.append({'uri':row['uri'],'date':row['date'],'baseline':control,'arms':arms})
            if i%16==0 or i==len(expected):
                atomic_json(output/'progress.json',{'state':'running','pid':os.getpid(),'stage':part,
                    'processed':i,'total':len(expected),'resource':limits.sample(),'updated_utc':now()})
        atomic_json(output/(part+'.json'),result)
        return result

    old_rows = batch('hold','train',options)
    hold = tally(old_rows)
    held_base = totals([r['baseline'] for r in old_rows])
    choices_by_method = {}
    for way in WAYS:
        variations = [(cut,way,hold[f'{way}:{cut:.2f}']['score']) for cut in SEEDS]
        verified = [r for r in variations if r[2]['matched']>=held_base['matched']
                    and r[2]['unmatched']<=held_base['unmatched']]
        pick = max(verified or variations, key=lambda row:(row[2]['matched']-row[2]['unmatched'],row[2]['matched'],-row[0]))
        choices_by_method[way] = {'threshold':pick[0],'hold_qualified':bool(verified),'held_score':pick[2]}
    selected = [(r['threshold'],way) for way,r in choices_by_method.items()]
    atomic_json(output/'hold-selection.json',{'choices':choices_by_method,'all':hold,'baseline':held_base})
    rows = batch('development','validation',selected)
    core = totals([r['baseline'] for r in rows])
    protected = comparator['reports']['development']['arms']['replace_and_supported']['score']
    result = tally(rows)
    quiet = []
    dev = SegmentationDataset(dataset,'AR','validation')
    for item in read(archive/'quiet/rows.json'):
        if digest(dev.source(item['uri']))!=item['image_sha256']:
            raise ValueError('历史筛查资料指纹变化')
        p,q = arrays(dev,item)
        _,effects = evaluate(None,p,q,kernel,selected)
        quiet.append({'date':item['date'],'arms':effects})
    if len(quiet)!=screen['images']:
        raise ValueError('历史筛查范围不符')
    for threshold,way in selected:
        k = f'{way}:{threshold:.2f}'
        result[k].update(hold_qualified=choices_by_method[way]['hold_qualified'],
                         quiet_images_with_candidates=sum(row['arms'][k]>0 for row in quiet),
                         gate_core=gate(core,result[k]['score']),gate_protected=gate(protected,result[k]['score']))
    passers = [key for key,value in result.items() if value['hold_qualified'] and value['gate_core']
               and value['gate_protected'] and value['quiet_images_with_candidates']<=screen['enhanced_images_with_candidates']]
    atomic_json(output/'quiet.json',quiet)
    out = {'state':'completed','results':result,'baseline':core,'hold_baseline':held_base,
           'choices':choices_by_method,'passed':passers,'resource':limits.sample(),
           'hold_sha256':digest(output/'hold-selection.json'),'development_sha256':digest(output/'development.json'),
           'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',out)
    return out


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','training','corpus','archive','package','guard','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            print(run(**vars(args)),flush=True)
            atomic_json(args.output/'progress.json',{'state':'completed','updated_utc':now()})
        except InterruptedError:
            atomic_json(args.output/'progress.json',{'state':'paused','updated_utc':now()})
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
