"""Transfer a fixed AR split warning to an isolated 72-image training subgroup."""

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch

from .ar_candidate_consensus import regions
from .ar_candidate_consensus_guard import teacher_votes
from .ar_fragment_candidate import native_candidates
from .ar_fragment_residuals import overlap_table
from .ar_grouped_cohorts import observation_groups
from .ar_island_identity import decisions, evaluate_groups, pair_features
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_safe_island_pairing import features_with_context
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as frozen_model
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


def rejected(vote):
    return vote['same']==0 and vote['separate']==1


def compare(uri, native, reference, before, proposals):
    if pair_regions(native>0,reference,'AR') != before:
        raise ValueError('原始候选逐图匹配无法复现')
    table = overlap_table(native,reference,before)
    arms = {}
    for name,pairs in (('geometry',[p['ids'] for p in proposals]),
                       ('guard',[p['ids'] for p in proposals if not rejected(p)])):
        score = evaluate_groups(table,pairs)
        old,new = matched_ids(before),matched_ids(score)
        arms[name] = {'score':score,'pairs':pairs,'gained':sorted(new-old),'lost':sorted(old-new)}
    return {'uri':uri,'baseline':before,'proposals':proposals,'arms':arms}


def collect(rows):
    original = totals([r['baseline'] for r in rows])
    arms = {}
    for key in ('geometry','guard'):
        values = [r['arms'][key] for r in rows]
        score = totals([v['score'] for v in values])
        lost = sum(len(v['lost']) for v in values)
        arms[key] = {'score':score,'gained':sum(len(v['gained']) for v in values),'lost':lost,
                     'joins':sum(len(v['pairs']) for v in values),'pass':not lost and gate(original,score)}
    return {'images':len(rows),'baseline':original,'arms':arms}


@torch.inference_mode()
def run(dataset, experiment, transfer, candidate, consensus, corpus, geometry, fit, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    version = read(candidate/'candidate.json')
    cached = read(consensus/'summary.json')
    archive = read(corpus/'protocol.json')
    origin = read(geometry/'summary.json')
    source = read(transfer/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(x['test_accessed'] for x in (version,cached,archive,origin,source,fit))
            or version['data_sha256']!=manifest or archive['manifest_sha256']!=manifest
            or version['source_sha256']!=digest(transfer/'summary.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or read(candidate/'summary.json')['rows_sha256']!=digest(candidate/'masks.json')
            or cached['protocol_sha256']!=digest(consensus/'protocol.json')
            or cached['rows_sha256']['development']!=digest(consensus/'development.json')
            or read(consensus/'protocol.json')['geometry_sha256']!=digest(geometry/'summary.json')
            or any(digest(run_folder(experiment,k)/'best.pt')!=sha for k,sha in archive['models'].items())):
        raise ValueError('只接受冻结的模型与归组来源')
    training = SegmentationDataset(dataset,'AR','train')
    index = {r['uri']:r for r in training.rows}
    frozen = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'transfer.json')}
    other = set(fit['hold_uris']) | set(fit['training_uris'])
    if (len(frozen)!=72 or set(frozen)&other or not set(frozen)<=set(index)
            or totals(list(frozen.values()))!=source['transfer']['arms']['with_short_fallback']['score']
            or any(group.intersection(frozen) and group.intersection(other) for group in (
                {r['uri'] for r in members} for members in observation_groups(training.rows)))):
        raise ValueError('额外迁移图与原归组拟合或选择未隔离')
    prior_rule = origin['arms']['recover_only']
    plan = {'code_sha256':digest(__file__),'teacher_code_sha256':digest(Path(__file__).with_name('ar_candidate_consensus_guard.py')),
            'consensus_sha256':digest(consensus/'summary.json'),'candidate_sha256':digest(candidate/'candidate.json'),
            'transfer_sha256':digest(transfer/'transfer.json'),'geometry_sha256':digest(geometry/'summary.json'),
            'model_hashes':archive['models'],'rule':'Abstain when exactly one of three teachers sees two separate footprints and no teacher corroborates a joint footprint. Do not choose alternative pairs.',
            'selection_disclosure':'Rule motivated by observed prior development losses. Isolated training transfer evaluated first. Development is exploratory.',
            'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('迁移规则或档案指纹发生变化')
    atomic_json(path,plan)
    sha = digest(path)
    primary,card = load_model(package,device='cpu')
    aux,_ = load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('冻结主模型不同')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,2*RADIUS+1))
    rows = []
    limits = Resources()
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        primary,aux = primary.cuda().eval(),aux.cuda().eval()
        teachers = []
        for k in archive['models']:
            net,meta,_ = frozen_model(experiment,k,dataset)
            teachers.append((net,meta['config']['size']))
        for n,(uri,before) in enumerate(frozen.items(),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停，可从已保存的迁移样本继续')
            item = output/'transfer'/f'{n:03}.json'
            row = read(item)
            if row is None:
                with Image.open(training.source(uri)) as im:
                    gray = im.convert('L')
                native,_ = native_candidates(gray,primary,aux,version['display_lut'],card['config']['size'],'cuda')
                edges = list(features_with_context(pair_features(native,np.asarray(gray))))
                pairs = decisions(edges,prior_rule['model'],float(prior_rule['threshold']))
                proposals = []
                if pairs:
                    shown = gray.point(version['display_lut'])
                    views = [regions(predict(net,shown,size,'cuda'),kernel) for net,size in teachers]
                    _,votes = teacher_votes(native,views,[{'ids':p} for p in pairs])
                    proposals = [{'ids':p,**votes[tuple(p)]} for p in pairs]
                ref = np.load(training.source(index[uri]['mask_uri']),allow_pickle=False)
                row = compare(uri,native,ref,before,proposals)
                row['protocol_sha256'] = sha
                atomic_json(item,row)
            if row['uri']!=uri or row['protocol_sha256']!=sha:
                raise ValueError('迁移结果缓存变化')
            rows.append(row)
            if n%8==0 or n==len(frozen):
                atomic_json(output/'progress.json',{'state':'evaluating','processed':n,'total':len(frozen),'resource':limits.sample()})
    atomic_json(output/'transfer.json',rows)
    observed = collect(rows)
    developed = None
    if observed['arms']['guard']['pass']:
        data = SegmentationDataset(dataset,'AR','validation')
        references = {r['uri']:r for r in data.rows}
        masks = {r['uri']:r for r in read(candidate/'masks.json')}
        replay = []
        for row in read(consensus/'development.json'):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停开发集复放')
            uri = row['uri']
            entry = masks[uri]
            png = candidate/entry['asset']
            if digest(png)!=entry['mask_sha256']:
                raise ValueError('开发候选掩膜变化')
            with Image.open(png) as im:
                raster = np.asarray(im)
            ref = np.load(data.source(references[uri]['mask_uri']),allow_pickle=False)
            replay.append(compare(uri,raster,ref,row['baseline'],row['geometry_pairs']))
        developed = collect(replay)
        atomic_json(output/'development.json',replay)
    result = {'state':'completed','transfer':observed,'development':developed,'test_accessed':False,'deployed':False,
              'protocol_sha256':sha,'transfer_rows_sha256':digest(output/'transfer.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed'})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ('dataset','experiment','transfer','candidate','consensus','corpus','geometry','fit','package','output'):
        parser.add_argument('--'+k,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    args.fit = read(args.fit)
    with exclusive(args.output/'study.lock'):
        try:
            run(**vars(args))
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc)})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
