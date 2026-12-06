"""Check candidate frequency on the old AR quiet-window screening cohort."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import label
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


def run(dataset, package, quiet, replay, output):
    configure_environment()
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    prior, cohort, evidence = (read(quiet/name) for name in ('summary.json','cohort.json','screening.json'))
    protocol, comparison = (read(replay/name) for name in ('protocol.json','summary.json'))
    if (prior['test_accessed'] or comparison['test_accessed'] or comparison['state']!='completed'
            or comparison['protocol_sha256']!=digest(replay/'protocol.json')
            or prior['cohort_sha256']!=digest(quiet/'cohort.json') or cohort['screening_sha256']!=digest(quiet/'screening.json')):
        raise ValueError('只允许使用已归档的宁静期筛查和增强方案')
    cases = {r['id']:r for r in evidence if r['id'] in cohort['cases']}
    if len(cases)!=27 or len(cohort['cases'])!=len(cases):
        raise ValueError('宁静期筛查范围与旧归档不符')
    lut = protocol['display_luts'][protocol['arms'].index('contrast_stronger')]
    data = SegmentationDataset(dataset,'AR','validation')
    card = read(package/'model.json')
    record = {'code_sha256':digest(__file__),'historical_screening_sha256':cohort['screening_sha256'],
              'package_sha256':card['weights_sha256'],'weak_contrast_protocol_sha256':comparison['protocol_sha256'],
              'scope':'Fixed old SRS quiet-window screen. The observations are not independently confirmed negatives.',
              'test_accessed':False,'deployed':False}
    frozen = output/'protocol.json'
    if frozen.exists() and read(frozen)!=record:
        raise ValueError('筛查身份变化需要新报告')
    atomic_json(frozen,record)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        model, card = load_model(package)
        resource = Resources('cuda')
        for key,case in sorted(cases.items()):
            cached = read(quiet/'predictions'/key/'candidates.json')
            source = data.source(case['uri'])
            if cached['model']!=card['id'] or cached['image_sha256']!=digest(source):
                raise ValueError('宁静期识别或图片身份改变')
            saved = quiet/'predictions'/key/'candidate-probability.npy'
            if digest(saved)!=cached['assets']['candidate-probability.npy']:
                raise ValueError('宁静期历史概率摘要无效')
            old = np.load(saved,allow_pickle=False)
            with Image.open(source) as image:
                gray = image.convert('L')
            base = predict(model,gray,card['config']['size'],'cuda')
            if not np.allclose(old,base,atol=1e-6,rtol=0):
                raise ValueError('原始宁静期推理结果未能复现')
            enhanced = predict(model,gray.point(lut),card['config']['size'],'cuda')
            a,b = (label(regions(p,kernel))[1] for p in (base,enhanced))
            rows.append({'date':key,'uri':case['uri'],'baseline_candidates':a,'enhanced_candidates':b,
                         'changed_to_flagged':a==0 and b>0,'image_sha256':cached['image_sha256']})
        usage = resource.sample()
    atomic_json(output/'rows.json',rows)
    result = {**record,'state':'completed','images':len(rows),'resource':usage,
              'baseline_images_with_candidates':sum(r['baseline_candidates']>0 for r in rows),
              'enhanced_images_with_candidates':sum(r['enhanced_candidates']>0 for r in rows),
              'newly_flagged_dates':[r['date'] for r in rows if r['changed_to_flagged']],
              'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','quiet','replay','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
