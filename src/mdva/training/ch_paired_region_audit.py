"""Re-evaluate the existing aligned CH channel comparison under the 75/50 region rule."""

import argparse
from pathlib import Path

import numpy as np
from scipy.ndimage import binary_dilation, label

from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


NEIGHBORS = np.ones((3,3),dtype=bool)


def add_isolated(base, local):
    objects,count = label(local,structure=NEIGHBORS)
    keep = np.ones(count+1,dtype=bool)
    keep[np.unique(objects[binary_dilation(base,structure=NEIGHBORS)])] = False
    keep[0] = False
    return base | keep[objects]


def run(dataset, comparison, baseline, output):
    output = output_path(output,dataset)
    prior, observed = [read(p/'summary.json') for p in (comparison,baseline)]
    if (output.exists() or any(r['state']!='completed' or r['test_accessed'] for r in (prior,observed))
            or any(digest(p/'cases.json')!=r['cases_sha256']
                   for p,r in ((comparison,prior),(baseline,observed)))):
        raise ValueError('比较须使用固定训练档案与新目录')
    data = SegmentationDataset(dataset,'CH','train')
    indexed = {r['uri']:r for r in data.rows}
    historical = {r['uri']:r for r in read(baseline/'cases.json')}
    arms = ('aia193','aia171_193_211')
    policy = {'comparison_sha256':digest(comparison/'summary.json'),'baseline_sha256':digest(baseline/'summary.json'),
        'data_sha256':digest(dataset/'manifest-hashes.json'),'code_sha256':digest(__file__),
        'scope':'Previously fitted physical channel models replayed across exactly the same independent historical dates.',
        'test_accessed':False,'calibration_accessed':False}
    atomic_json(output/'protocol.json',policy)
    grouped = {}
    result = {}
    for group,frames in read(comparison/'cases.json').items():
        rows = []
        for frame in frames:
            uri = frame['uri']
            reference = np.load(data.source(indexed[uri]['mask_uri']),allow_pickle=False)
            paths = [(comparison,frame),(baseline,historical[uri])]
            grids = []
            for source,record in paths:
                path = (source/record['mask_artifact']).resolve()
                if not path.is_relative_to(source.resolve()) or digest(path)!=record['mask_sha256']:
                    raise ValueError('配准候选掩膜被更改')
                grids.append(path)
            with np.load(grids[0],allow_pickle=False) as channels, np.load(grids[1],allow_pickle=False) as primary:
                base = primary['components']>0
                masks = {'c2':base,**{arm:add_isolated(base,channels[arm]) for arm in arms}}
            refs,count = label(reference>0,structure=NEIGHBORS)
            area = np.bincount(refs.ravel(),minlength=count+1)
            small = set(np.flatnonzero((area<1024)&(area>0)))-{0}
            scores = {name:pair_regions(mask,reference,'CH') for name,mask in masks.items()}
            rows.append({'uri':uri,'utc':frame['time_utc'],'small_references':len(small),'scores':scores,
                'small_matched':{name:sum(r['reference'] in small for r in score['matching_regions'])
                                 for name,score in scores.items()}})
        grouped[group] = rows
        result[group] = {'images':len(rows),'small_references':sum(r['small_references'] for r in rows),
            'arms':{name:{**totals([r['scores'][name] for r in rows]),
                          'small_matched':sum(r['small_matched'][name] for r in rows)}
                    for name in ('c2',*arms)}}
    atomic_json(output/'images.json',grouped)
    atomic_json(output/'summary.json',{'state':'completed','recorded_utc':now(),'groups':result,
        'protocol_sha256':digest(output/'protocol.json'),'images_sha256':digest(output/'images.json'),
        'test_accessed':False,'released':False})


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','comparison','baseline','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    run(**vars(parser.parse_args()))
