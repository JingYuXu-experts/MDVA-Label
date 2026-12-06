"""Keep the object-trained sensitivity while constraining candidates to corroborated shapes."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_three_view_select import Component, as_mask, conflicts, overlap, prepare
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


ARMS = ('replace_anchors','replace_and_supported')


def components(mask):
    raster,_ = label(mask)
    rows = []
    for i,(y,x) in enumerate(find_objects(raster),1):
        cut = raster[y,x]==i
        rows.append(Component(3,i,(y.start,y.stop,x.start,x.stop),cut,int(cut.sum()),None,()))
    return rows


def protect(anchors, updated, core_scores, extra=False):
    out = anchors.copy()
    actions = []
    used = set()
    for candidate in sorted(updated,key=lambda row:(-row.area,row.identity)):
        touching = [old for old in anchors if conflicts(candidate,old)]
        if len(touching)>1:
            continue
        anchor = touching[0] if touching else None
        if anchor is not None:
            if (anchor.identity in used or overlap(anchor,candidate)<.80*anchor.area
                    or not .80*anchor.area<=candidate.area<=2.5*anchor.area):
                continue
        elif not extra:
            continue
        y0,y1,x0,x1 = candidate.box
        support = core_scores[y0:y1,x0:x1][candidate.patch]
        if anchor is None and (np.mean(support>=.35)<.50 or float(np.quantile(support,.90))<.45):
            continue
        if any(conflicts(candidate,old) for old in out if old is not anchor):
            continue
        if anchor:
            out = [v for v in out if v is not anchor]
            used.add(anchor.identity)
        out.append(candidate)
        actions.append({'kind':'replace' if anchor else 'add','old':anchor.identity if anchor else None,
                        'new':candidate.identity,'box':list(candidate.box)})
    return out,actions


@torch.inference_mode()
def run(dataset, experiment, training, corpus, archive, package, output):
    from .diagnose import load_model as load_frozen
    from .run_locations import run_folder
    configure_environment()
    cv2.setNumThreads(1)
    archived,trained,quiet = (read(path/'summary.json') for path in (corpus,training,archive/'quiet'))
    experiment_data = read(training/'protocol.json')
    snapshot = read(archive/'s42/protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (archived,trained,quiet))
            or experiment_data['manifest_sha256']!=manifest or snapshot['manifest_sha256']!=manifest
            or trained['protocol_sha256']!=digest(training/'protocol.json')
            or archived['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest
            or quiet['rows_sha256']!=digest(archive/'quiet/rows.json')
            or any(archived['rows_sha256'][p]!=digest(corpus/(p+'.json')) for p in ('hold','development'))):
        raise ValueError('使用同一已核验开发对照')
    path = training/'instance_coverage/last.pt'
    checkpoint = digest(path)
    if checkpoint!=trained['results']['instance_coverage']['development']['checkpoint_sha256']:
        raise ValueError('使用已完成的逐实例模型')
    if digest(run_folder(experiment,MODELS[0])/'best.pt')!=snapshot['checkpoint_sha256']:
        raise ValueError('原模型权重身份变化')
    plan = {'code_sha256':digest(__file__),'training_sha256':digest(training/'summary.json'),
            'corpus_sha256':digest(corpus/'summary.json'),'checkpoint_sha256':checkpoint,
            'contrast_sha256':digest(archive/'s42/protocol.json'),'retained_anchor_minimum':.8,
            'maximum_area_expansion':2.5,'addition_support_floor':.35,'addition_support_minimum':.50,
            'addition_p90_floor':.45,'test_accessed':False}
    plan_path = output/'protocol.json'
    if plan_path.exists() and read(plan_path)!=plan:
        raise ValueError('轮廓处理协议发生变化')
    atomic_json(plan_path,plan)
    torch.cuda.set_per_process_memory_fraction(.73)
    baseline,info, saved = load_frozen(experiment,MODELS[0],dataset)
    del saved
    model,card = load_model(package,device='cpu')
    if card['weights_sha256']!=experiment_data['weights_sha256']:
        raise ValueError('训练使用的架构包身份改变')
    trained_state = load_checkpoint(path)
    if (trained_state['identity']!=read(path.parent/'identity.json')
            or trained_state['epoch']!=experiment_data['epochs']):
        raise ValueError('模型检查点不是冻结末轮')
    model.load_state_dict(trained_state['model'])
    del trained_state
    model.cuda().eval()
    lut = snapshot['display_luts'][snapshot['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    resources = Resources()
    reports = {}
    for part,split in (('hold','train'),('development','validation')):
        data = SegmentationDataset(dataset,'AR',split)
        known = {row['uri']:row for row in data.rows}
        records = read(corpus/(part+'.json'))
        dest = path.parent if part=='development' else path.parent/part
        report = trained['results']['instance_coverage'][part]
        output_rows = dest/'development-rows.json'
        if report['rows_sha256']!=digest(output_rows):
            raise ValueError('旧模型逐图结果变化')
        expected = {r['uri']:r['score'] for r in read(output_rows)}
        if set(expected)!={r['uri'] for r in records}:
            raise ValueError('使用相同的逐图名单')
        rows = []
        for i,entry in enumerate(records,1):
            if (output/'PAUSE').exists():
                return None
            uri = entry['uri']
            with Image.open(data.source(uri)) as image:
                gray = image.convert('L').point(lut)
            ref = np.load(data.source(known[uri]['mask_uri']),allow_pickle=False)
            current = predict(model,gray,card['config']['size'],'cuda')
            primary = predict(baseline,gray,info['config']['size'],'cuda')
            first = regions(primary,kernel)
            last = regions(current,kernel)
            anchors = [a for a in prepare(corpus/part/entry['file'],entry) if a.view==0]
            score = entry['scores'][MODELS[0]]
            if not np.array_equal(as_mask(anchors),first) or pair_regions(last,ref,'AR')!=expected[uri]:
                raise ValueError('两个冻结检查点均须复现')
            ids = matched_ids(score)
            parts = components(last)
            results = {}
            for arm in ARMS:
                chosen,actions = protect(anchors,parts,primary,extra=(arm=='replace_and_supported'))
                result = pair_regions(as_mask(chosen),ref,'AR')
                if len(chosen)!=result['candidates']:
                    raise ValueError('候选不得与其他活动区合并')
                matched = matched_ids(result)
                results[arm] = {'score':result,'gained':sorted(matched-ids),'lost':sorted(ids-matched),'actions':actions}
            rows.append({'uri':uri,'date':entry['date'],'baseline':score,'arms':results})
            if i%16==0 or i==len(records):
                atomic_json(output/'progress.json',{'state':'running','pid':os.getpid(),'part':part,'processed':i,
                                                   'total':len(records),'resource':resources.sample(),'updated_utc':now()})
        atomic_json(output/(part+'.json'),rows)
        scores = {}
        for arm in ARMS:
            items = [row['arms'][arm] for row in rows]
            scores[arm] = {'score':totals([r['score'] for r in items]),
                           **{key:sum(len(r[key]) for r in items) for key in ('gained','lost','actions')}}
        reports[part] = {'arms':scores,'baseline':totals([r['baseline'] for r in rows]),
                         'rows_sha256':digest(output/(part+'.json'))}
    records = []
    for row in read(archive/'quiet/rows.json'):
        source = data.source(row['uri'])
        if digest(source)!=row['image_sha256']:
            raise ValueError('旧宁静期筛查资料变化')
        with Image.open(source) as image:
            gray = image.convert('L').point(lut)
        p = predict(baseline,gray,info['config']['size'],'cuda')
        q = predict(model,gray,card['config']['size'],'cuda')
        anchors = components(regions(p,kernel))
        available = components(regions(q,kernel))
        values = {arm:len(protect(anchors,available,p,extra=(arm=='replace_and_supported'))[0]) for arm in ARMS}
        records.append({'date':row['date'],'baseline':len(anchors),'arms':values})
    if sum(r['baseline']>0 for r in records)!=quiet['enhanced_images_with_candidates']:
        raise ValueError('宁静期筛查基准未复现')
    atomic_json(output/'quiet.json',records)
    screening = {arm:sum(r['arms'][arm]>0 for r in records) for arm in ARMS}
    hold,dev = reports['hold'],reports['development']
    passed = [arm for arm in ARMS if gate(dev['baseline'],dev['arms'][arm]['score'])
              and hold['arms'][arm]['score']['unmatched']<=hold['baseline']['unmatched']
              and hold['arms'][arm]['score']['matched']>=hold['baseline']['matched']
              and screening[arm]<=quiet['enhanced_images_with_candidates']]
    result = {'state':'completed','reports':reports,'quiet_with_candidates':screening,
              'quiet_count':len(records),'passed':passed,'test_accessed':False,'deployed':False,
              'quiet_is_verified_negative':False,'protocol_sha256':digest(plan_path),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','training','corpus','archive','package','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            report = run(**vars(args))
            atomic_json(args.output/'progress.json',{'state':'completed' if report else 'paused','updated_utc':now()})
            print(report,flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
