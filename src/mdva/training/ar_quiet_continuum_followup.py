"""Follow the quiet-window AR candidates with historical HMI and same-time continuum."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_continuum_geometry import inspect_pair, read_native
from .ar_hmi_candidate_neighbors import checked_frame, evaluate, neighbor, reports
from .ar_hmi_registration import FILENAME
from .datasets import read_frozen, resolve_uri
from .durable import atomic_json
from .forecast_srs_availability import lookup_day, utc
from .journal import read
from .runtime import digest, now, output_path


OFFSETS = (-24,-12,12,24)


def run(dataset, study, output):
    output = output_path(output,dataset)
    if (output/'summary.json').exists() or output.is_relative_to(study.resolve()):
        raise ValueError('复核使用新的独立目录')
    summary = read(study/'summary.json')
    if (summary['state']!='completed' or summary['test_accessed']
            or summary['cases_sha256']!=digest(study/'cases.json')
            or summary['cohort_sha256']!=digest(study/'cohort.json')
            or read(study/'cohort.json')['screening_sha256']!=digest(study/'screening.json')):
        raise ValueError('宁静窗口复核来源身份不符')
    inputs = {r['id']:r for r in read(study/'screening.json')}
    verified = {r['uri']:r['sha256'] for r in read_frozen(dataset,'source-files.jsonl')}
    observations = read_frozen(dataset,'observations.jsonl')
    sources = read(dataset/'sources.json')
    results = []
    for row in read(study/'cases.json'):
        if not row['regions']:
            continue
        case = inputs[row['id']]
        image = resolve_uri(case['uri'],sources)
        if digest(image)!=case['sha256']:
            raise ValueError('显示磁图与历史输入不同')
        stamp = datetime.strptime(FILENAME.fullmatch(image.name)[1],'%Y%m%d_%H%M%S')
        stamp_utc = utc(case['time_utc'])
        peers = [r['uri'] for r in observations if r['valid'] and r['time_utc']==case['time_utc']
                 and r['uri'].endswith('.continuum.jpg') and r['uri'].startswith('@solar_obs/')]
        continuum = {'state':'missing_or_ambiguous','matches':len(peers)}
        if len(peers)==1:
            other = resolve_uri(peers[0],sources)
            if digest(other)!=verified[peers[0]]:
                raise ValueError('连续谱与冻结清单不同')
            geometry = inspect_pair(read_native(image),read_native(other))
            continuum = {**geometry,'uri':peers[0],'sha256':verified[peers[0]],'time_utc':case['time_utc']}
        folder = study/'hmi'/case['id']
        physical = case['physical']
        aligned = folder/'aligned-los.npy'
        if digest(aligned)!=physical['array_sha256']:
            raise ValueError('配准磁场与归档身份不同')
        _,header,_,observed = checked_frame(next(folder.glob('*.fits')),physical['source'],stamp)
        registration = physical['registration']
        case_dir = output/case['id']
        case_dir.mkdir(parents=True,exist_ok=True)
        with ThreadPoolExecutor(max_workers=len(OFFSETS)) as pool:
            fetched = dict(zip(OFFSETS,pool.map(
                lambda hours:neighbor(stamp+timedelta(hours=hours),case_dir,None),OFFSETS),strict=True))
        chosen = (
            next((key for key in (-12,-24) if fetched[key][0] is not None),-12),
            next((key for key in (12,24) if fetched[key][0] is not None),12),
        )
        frames = {key:fetched[key] for key in chosen}
        bulletins = reports(lookup_day(stamp_utc),case_dir/'srs',stamp_utc,header,registration,study)
        field = np.load(aligned,allow_pickle=False)
        with Image.open(image) as gray:
            regions = [evaluate(region,gray,field,header,registration,frames,bulletins,
                                case_dir/f"region-{region['component']}.png",observed,'howard')
                       for region in row['regions']]
        results.append({'id':case['id'],'continuum':continuum,'neighbor_sources':{
            str(k):{'quality_checked':v[0] is not None,**v[1]} for k,v in fetched.items()},
            'regions':regions,'state':'needs_review'})
    atomic_json(output/'summary.json',{'state':'completed','recorded_utc':now(),
        'code_sha256':digest(__file__),'input_sha256':digest(study/'summary.json'),
        'cases':results,'test_accessed':False})


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','study','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    run(**vars(parser.parse_args()))
