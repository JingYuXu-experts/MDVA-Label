"""Compare paper-informed HMI display conversion on remaining old development dates."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import torch

from . import ar_fits_display_bridge as bridge
from .ar_hmi_registration import fits_field, sample, source_grid
from .datasets import SegmentationDataset
from .durable import atomic_json
from .hmi_source_audit import tai_utc
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


MODES = ('jpg','empirical_disk','empirical_finite','paper_range_finite')
PAPER = 'https://doi.org/10.1038/s41597-026-08005-5'


def finite_render(field, points, values, background):
    target = np.full(field.shape,background,dtype=np.uint8)
    visible = np.isfinite(field)
    target[visible] = np.rint(np.interp(field[visible],points,values)).astype(np.uint8)
    return target


def render_actions(field, geometry, profile):
    transform = (geometry,profile['orientation'],profile['geometry_adjustment'],bridge.X,bridge.Y)
    projected = sample(field,*transform)
    empirical = profile['field_knots_gauss'],profile['display_knots_0_255'],profile['background']
    # Author-specified clipping is before image interpolation. The cached input
    # is already sampled at 1024, so this is not a reproduction of the author's 4096 script.
    published_range = sample(np.clip(field,-500,500),*transform)
    return {'empirical_disk':bridge.render(projected,*empirical),
            'empirical_finite':finite_render(projected,*empirical),
            'paper_range_finite':finite_render(published_range,(-500,500),(0,255),profile['background'])}


def run(dataset, archive, package, parent_study, author_script, output):
    torch.set_num_threads(2)
    report = read(parent_study/'summary.json')
    prior = read(parent_study/'protocol.json')
    profile = read(parent_study/'profile.json')
    if report['test_accessed'] or report['profile_sha256']!=digest(parent_study/'profile.json'):
        raise ValueError('父研究不是可复查的旧开发转换')
    pools,receipts = bridge.allocate(archive)
    exposed = set(prior['development_rows'])
    choices = bridge.even_selection([item for uri,item in pools['validation'].items() if uri not in exposed],32)
    development = SegmentationDataset(dataset,'AR','validation')
    registered = {r['uri']:r for r in development.rows}
    output = output_path(output,dataset)
    protocol = {'archive_sha256':receipts,'prior_summary_sha256':digest(parent_study/'summary.json'),
                'profile_sha256':report['profile_sha256'],'author_script_sha256':digest(author_script),'paper':PAPER,
                'code_sha256':digest(__file__),'existing_weights_sha256':digest(package/'weights.safetensors'),
                'old_development_overlap':False,'test_accessed':False,'modes':list(MODES),
                'development_uris':[c['uri'] for c in choices]}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('证据版本变化')
    atomic_json(path,protocol)
    model,card = load_model(package,device='cpu')
    if card['id']!='AR-A0-s42':
        raise ValueError('需要同一现用模型权重')
    results = []
    for pair in choices:
        row = registered[pair['uri']]
        filepath = pair['folder']/pair['source']['filename']
        if digest(filepath)!=pair['source']['sha256']:
            raise ValueError('原始FITS校验失败')
        field,header = fits_field(filepath)
        if header['QUALITY']!=0 or tai_utc(header['T_REC']).isoformat()!=row['time_utc']:
            raise ValueError('图像时间不配对或存在质量标志')
        images = {'jpg':bridge.original_gray(development,row),**render_actions(field,source_grid(header),profile)}
        refs = np.load(development.source(row['mask_uri']),allow_pickle=False)
        total_edge = {int(uid) for uid in np.unique(refs) if uid>0 and
                      np.median(bridge.DISTANCE[refs==uid])>.75*bridge.DISPLAY_RADIUS}
        values = {}
        for mode,img in images.items():
            score = pair_regions(bridge.predicted(model,img,card['config']['size']),refs,'AR')
            covered = {r['reference'] for r in score['matching_regions']}
            values[mode] = {'score':score,'outer_disk_reference_count':len(total_edge),'outer_disk_matched':len(total_edge&covered)}
        results.append({'uri':row['uri'],'date':row['date'],'results':values})
    atomic_json(output/'rows.json',results)
    all_modes = {mode:{**totals([r['results'][mode]['score'] for r in results]),
                     **{key:sum(r['results'][mode][key] for r in results) for key in ('outer_disk_reference_count','outer_disk_matched')}}
                 for mode in MODES}
    outcome = {'state':'completed','results':all_modes,'images':len(results),
                'scope':'Paired new subset of old development, no new test access or application release.',
                'protocol_sha256':digest(path),'rows_sha256':digest(output/'rows.json'),'updated_utc':now(),'test_accessed':False}
    atomic_json(output/'summary.json',outcome)
    return outcome


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','archive','package','parent-study','author-script','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
