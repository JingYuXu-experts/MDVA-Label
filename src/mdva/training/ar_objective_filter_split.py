"""Freeze a training-only candidate-filter fit split away from the two trial cohorts."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, output_path


def run(dataset,training,cohorts,output):
    prior,groups = read(training/'protocol.json'),read(cohorts)
    report = read(training/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (prior['test_accessed'] or groups['test_accessed'] or groups['split']!='train' or report['test_accessed']
            or report['state']!='completed' or report['protocol_sha256']!=digest(training/'protocol.json')
            or any(r['manifest_sha256']!=manifest for r in (prior,groups))):
        raise ValueError('候选筛选只能使用冻结训练数据')
    training_set,hold = set(prior['training_uris']),set(prior['hold_uris'])
    combined = training_set|hold
    available = SegmentationDataset(dataset,'AR','train')
    original = {r['uri']:r for r in available.rows}
    enrolled = [uri for group in groups['groups'] for uri in group['uris']]
    if len(set(enrolled))!=len(enrolled) or original.keys()!=set(enrolled) or not combined<=original.keys() or training_set&hold:
        raise ValueError('已有训练及留出清单关系无法核对')
    chosen = [group for group in groups['groups'] if combined.isdisjoint(group['uris'])]
    new_ids = {n for group in chosen for n in group['noaa_ids']}
    old_ids = {n for uri in combined for n in original[uri]['noaa_ids']}
    fit = [original[uri] for g in chosen for uri in g['uris']]
    if new_ids&old_ids or {r['date'] for r in fit}&{original[uri]['date'] for uri in combined}:
        raise ValueError('筛选拟合与模型训练或留出共享观测或活动区编号')
    areas = [v for row in fit for k,v in row['mask_statistics']['pixels'].items() if int(k)>0]
    record = {'state':'frozen_metadata_only',
              'purpose':'Learn candidate filtering on unused training date/NOAA groups; the existing 96 hold images are for rule checks.',
              'manifest_sha256':manifest,'training_protocol_sha256':digest(training/'protocol.json'),
              'groups_sha256':digest(cohorts),'fit_groups':len(chosen),'fit_images':len(fit),
              'fit_uris':sorted(r['uri'] for r in fit),'hold_uris':sorted(hold),'referenced_regions':len(areas),
              'small_regions':sum(area<256 for area in areas),'empty_reference_images':sum(
                  not any(int(k)>0 for k in r['mask_statistics']['pixels']) for r in fit),
              'fit_years':dict(Counter(r['date'][:4] for r in fit)),
              'test_accessed':False,'filter_fitted':False}
    target = output/'filter-split.json'
    if target.exists() and read(target)!=record:
        raise ValueError('训练筛选清单已冻结')
    atomic_json(target,record)
    return record


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','cohorts','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    report = run(**vars(args))
    print({k:v for k,v in report.items() if not k.endswith('_uris')},flush=True)
