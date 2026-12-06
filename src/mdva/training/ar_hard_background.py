"""Collect high-scoring AR candidates and small references from isolated training images."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, find_objects, label
import torch

from .ar_candidate_consensus import regions
from .ar_protected_merge import RADIUS
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


PEAK = .80
SMALL = 256
REFERENCE_MARGIN = 12


def components(scores, reference, kernel):
    if scores.shape != reference.shape or not np.isfinite(scores).all():
        raise ValueError('模型分数与人工标注无法在原生网格核对')
    mask = regions(scores, kernel)
    raster, _ = label(mask)
    summary = pair_regions(mask, reference, 'AR')
    matches = {item['candidate']: item for item in summary['matching_regions']}
    if np.any(reference):
        near = binary_dilation(reference > 0, iterations=REFERENCE_MARGIN)
    else:
        near = reference > 0
    found = []
    for number, box in enumerate(find_objects(raster), 1):
        pixels = raster[box] == number
        s = scores[box][pixels]
        if float(s.max()) < PEAK:
            continue
        y, x = box
        overlap = np.count_nonzero(reference[box][pixels])
        if number in matches:
            role = 'matched_control'
        elif overlap:
            role = 'unmatched_overlapping_reference'
        elif near[box][pixels].any():
            role = 'unmatched_near_reference'
        else:
            role = 'unmatched_away_from_reference'
        found.append({'id': number, 'role': role, 'bbox_xyxy': [x.start, y.start, x.stop, y.stop],
                      'area': len(s), 'peak': float(s.max()), 'mean': float(s.mean()),
                      'overlap_reference_pixels': int(overlap), 'match': matches.get(number)})
    return raster, found


def small_references(ref, candidates, areas):
    detected = {r['match']['reference'] for r in candidates if r['match']}
    output = []
    for raw, area in areas.items():
        number = int(raw)
        if not number or area >= SMALL:
            continue
        y, x = np.where(ref == number)
        if len(y) != area:
            raise ValueError('人工标注的面积与冻结清单不符')
        output.append({'id': number, 'role': 'small_reference_matched' if number in detected else 'small_reference_missed',
                       'area': area, 'bbox_xyxy': [int(x.min()), int(y.min()), int(x.max())+1, int(y.max())+1]})
    return output


def split_rows(data, fold, trained):
    by_uri = {r['uri']: r for r in data.rows}
    fit = fold['fit_uris']
    excluded = set(trained['training_uris']) | set(trained['hold_uris'])
    if (len(fit) != 72 or len(set(fit)) != len(fit) or not excluded.isdisjoint(fit)
            or not (set(fit) | excluded) <= by_uri.keys()):
        raise ValueError('候选只能来自冻结的72张训练图，且不能与训练适配或留出清单重叠')
    held_rows = [by_uri[u] for u in excluded]
    selected = [by_uri[u] for u in fit]
    for key in ('date', 'observation_group'):
        if {r[key] for r in held_rows} & {r[key] for r in selected}:
            raise ValueError('难背景候选与训练适配或留出共享观测组')
    if {n for r in held_rows for n in r['noaa_ids']} & {n for r in selected for n in r['noaa_ids']}:
        raise ValueError('难背景候选与训练适配或留出共享 NOAA 编号')
    return selected


@torch.inference_mode()
def run(dataset, training, split, archive, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    fold, trained, result, display = (
        read(p) for p in (split, training/'protocol.json', training/'summary.json', archive/'s42/protocol.json')
    )
    manifest = digest(dataset/'manifest-hashes.json')
    checkpoint = training/'instance_coverage/last.pt'
    weight_sha = digest(checkpoint)
    trained_sha = digest(training/'protocol.json')
    if (any(r['test_accessed'] for r in (fold, trained, result, display))
            or any(r['manifest_sha256'] != manifest for r in (fold, trained, display))
            or result['state'] != 'completed' or result['protocol_sha256'] != trained_sha
            or fold['training_protocol_sha256'] != trained_sha
            or weight_sha != result['results']['instance_coverage']['development']['checkpoint_sha256']):
        raise ValueError('冻结训练或权重身份不符')
    data = SegmentationDataset(dataset, 'AR', 'train')
    selected = split_rows(data, fold, trained)
    protocol = {'code_sha256': digest(__file__), 'manifest_sha256': manifest, 'split_sha256': digest(split),
                'weights_sha256': weight_sha, 'training_protocol_sha256': trained_sha,
                'display_sha256': digest(archive/'s42/protocol.json'), 'peak': PEAK,
                'image_uris': [r['uri'] for r in selected], 'test_accessed': False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan) != protocol:
        raise ValueError('难背景清单已冻结，不允许混用运行版本')
    atomic_json(plan, protocol)
    identity = digest(plan)
    torch.cuda.set_per_process_memory_fraction(.73)
    model, card = load_model(package, device='cpu')
    state = load_checkpoint(checkpoint)
    if (state['identity'] != read(checkpoint.parent/'identity.json') or state['epoch'] != trained['epochs']
            or card['weights_sha256'] != trained['weights_sha256']):
        raise ValueError('逐活动区训练权重检查未通过')
    model.load_state_dict(state['model'])
    del state
    model.cuda().eval()
    lookup = display['display_luts'][display['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*RADIUS+1,)*2)
    resources = Resources()
    rows = []
    for i, row in enumerate(selected, 1):
        if (output/'PAUSE').exists():
            return {'state': 'paused', 'processed': len(rows), 'total': len(selected)}
        path = output/'rows'/f'{i:03}.json'
        asset = output/'rows'/f'{i:03}.npz'
        earlier = read(path)
        if earlier:
            if (earlier['protocol_sha256'] != identity or earlier['uri'] != row['uri']
                    or earlier['raster_sha256'] != digest(asset)):
                raise ValueError('现有候选对应不同输入或已变更')
        else:
            with Image.open(data.source(row['uri'])) as image:
                scores = predict(model, image.convert('L').point(lookup), card['config']['size'], 'cuda')
            ref = np.load(data.source(row['mask_uri']), allow_pickle=False)
            raster, found = components(scores, ref, kernel)
            if int(raster.max()) > np.iinfo(np.uint16).max:
                raise ValueError('候选连通域过多，无法持久化')
            commit(asset, lambda stream: np.savez_compressed(stream, labels=raster.astype(np.uint16)))
            earlier = {'uri': row['uri'], 'date': row['date'], 'time_utc': row['time_utc'],
                       'mask_uri': row['mask_uri'], 'noaa_ids': row['noaa_ids'],
                       'image_sha256': data.fingerprints[row['uri']]['sha256'],
                       'raster': str(asset.relative_to(output).as_posix()), 'raster_sha256': digest(asset),
                       'protocol_sha256': identity, 'candidates': found,
                       'small_references': small_references(ref, found, row['mask_statistics']['pixels'])}
            atomic_json(path, earlier)
        rows.append(earlier)
        if i % 8 == 0 or i == len(selected):
            atomic_json(output/'progress.json', {'state': 'running', 'stage': 'mining', 'pid': os.getpid(),
                                                 'processed': i, 'total': len(selected), 'updated_utc': now()})
    from collections import Counter
    atomic_json(output/'rows.json', rows)
    return {'state': 'completed', 'images': len(rows), 'protocol_sha256': identity,
            'candidate_roles': dict(Counter(r['role'] for row in rows for r in row['candidates'])),
            'small_reference_roles': dict(Counter(r['role'] for row in rows for r in row['small_references'])),
            'rows_sha256': digest(output/'rows.json'), 'test_accessed': False, 'deployed': False,
            'resource': resources.sample(), 'updated_utc': now()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset', 'training', 'split', 'archive', 'package', 'output'):
        parser.add_argument('--'+key, required=True, type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output, args.dataset)
    with exclusive(args.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            report = run(**vars(args))
            if report['state'] == 'completed':
                atomic_json(args.output/'summary.json', report)
            atomic_json(args.output/'progress.json', report)
            print(report, flush=True)
        except Exception as error:
            atomic_json(args.output/'progress.json', {'state': 'failed', 'error': str(error), 'updated_utc': now()})
            raise
