"""Check the frozen AR two-view review rules against archived quiet-window images."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import label
import torch

from .ar_dual_view_guard import ARMS, apply_policy, candidates
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .runtime import configure_environment, digest, exclusive, now, output_path


def run(dataset, package, prior, replay, guard):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(guard/'quiet',dataset)
    old = read(prior/'summary.json')
    replay_report = read(replay/'s42/summary.json')
    replay_plan = read(replay/'s42/protocol.json')
    quiet = read(replay/'quiet/summary.json')
    report = read(guard/'summary.json')
    policy = read(guard/'policy.json')
    if (any(r['test_accessed'] for r in (old,replay_report,quiet,report))
            or report['state']!='completed' or report['policy_sha256']!=digest(guard/'policy.json')
            or read(guard/'protocol.json')['replay_sha256']!=digest(replay/'s42/summary.json')
            or replay_report['protocol_sha256']!=digest(replay/'s42/protocol.json')
            or quiet['rows_sha256']!=digest(replay/'quiet/rows.json')
            or read(prior/'cohort.json')['screening_sha256']!=digest(prior/'screening.json')):
        raise ValueError('双视图或宁静期筛查身份不符')
    rows = read(replay/'quiet/rows.json')
    if len(rows)!=27:
        raise ValueError('只用旧的27张独立宁静时间窗筛查')
    lut = replay_plan['display_luts'][replay_plan['arms'].index('contrast_stronger')]
    data = SegmentationDataset(dataset,'AR','validation')
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    result = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        model,card = load_model(package)
        if card['weights_sha256']!=quiet['package_sha256']:
            raise ValueError('只用上一次宁静期筛查的原始权重')
        size = card['config']['size']
        for expected in rows:
            path = data.source(expected['uri'])
            if digest(path)!=expected['image_sha256']:
                raise ValueError('宁静期筛查原图身份变化')
            with Image.open(path) as file:
                gray = file.convert('L')
            p,q = (predict(model,im,size,'cuda') for im in (gray,gray.point(lut)))
            raw,bright,components = candidates(np.asarray(gray),p,q,kernel)
            if raw.max()!=expected['baseline_candidates'] or bright.max()!=expected['enhanced_candidates']:
                raise ValueError('无法复算已保存的宁静期候选数')
            masks,changes = apply_policy(raw,bright,components,policy)
            result.append({'date':expected['date'],'source_candidates':int(bright.max()),
                           'arms':{name:{'automatic':label(masks[name])[1],'review':len(changes[name]['deferred'])}
                                   for name in ARMS}})
    atomic_json(output/'rows.json',result)
    aggregate = {name:{f'images_with_{key}':sum(r['arms'][name][key]>0 for r in result)
                       for key in ('automatic','review')} for name in ARMS}
    summary = {'state':'completed','images':len(rows),'results':aggregate,
               'policy_sha256':report['policy_sha256'],'comparison_sha256':digest(replay/'quiet/summary.json'),
               'rows_sha256':digest(output/'rows.json'),'independent_negatives_confirmed':False,
               'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','prior','replay','guard'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
