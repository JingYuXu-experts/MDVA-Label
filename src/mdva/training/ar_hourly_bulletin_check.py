"""Check whether pre-observation NOAA positions distinguish the audited AR fragments."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_srs_geometry_audit import MAX_PIXEL_DISTANCE, load_coordinates
from .durable import atomic_json
from .forecast_srs_availability import fetch, lookup_day, utc
from .journal import read
from .runtime import digest, exclusive, now, output_path


def run(dataset, frozen, physical, hourly, output):
    identity, records = read(hourly/'protocol.json'), read(hourly/'summary.json')
    receipt = read(frozen/'summary.json')
    if (any(r['test_accessed'] for r in (identity,records,receipt))
            or digest(hourly/'protocol.json')!=records['protocol_sha256']
            or digest(hourly/'cases.json')!=records['cases_sha256']
            or digest(frozen/'masks.json')!=receipt['rows_sha256']
            or identity['candidate_sha256']!=receipt['version_sha256']):
        raise ValueError('时序或候选来源不一致')
    catalog, sources = training_pool(physical,digest(dataset/'manifest-hashes.json'))
    if sources!=identity['sources']:
        raise ValueError('冻结磁图来源已改变')
    cases = read(hourly/'cases.json')
    dates = {r['uri']:lookup_day(utc(r['utc'])) for r in cases}
    disks = {r['uri']:r for r in read(frozen/'masks.json')}

    def retrieve(day):
        try:
            return (*fetch(day,output/'srs'),None)
        except (ValueError,OSError) as exc:
            return None,None,str(exc)

    days = sorted(set(dates.values()))
    with ThreadPoolExecutor(max_workers=4) as workers:
        available = dict(zip(days,workers.map(retrieve,days),strict=True))
    rows = []
    for row in cases:
        uri = row['uri']
        day = dates[uri]
        source, sha, error = available[day]
        record = {'uri':uri,'kind':row['kind'],'day':day.isoformat(),'bulletin_sha256':sha}
        stamp = utc(row['utc'])
        if error or source['corrected_marker'] or utc(source['issued_utc'])>stamp:
            rows.append({**record,'state':'bulletin_unavailable','reason':error or '发布时间或版本未通过核对'})
            continue
        base = catalog['validation'][uri]
        t = datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        _,header,_,observed = checked_frame(base['folder']/base['source']['filename'],base['source'],t)
        if observed!=stamp or base['source']['sha256']!=row['current_source_sha256']:
            raise ValueError('基准观测来源变更')
        positions=load_coordinates((output/'srs'/f'{day:%Y%m%d}SRS.txt').read_bytes(),source,stamp,header,base['registration'])
        png = frozen/disks[uri]['asset']
        if digest(png)!=disks[uri]['mask_sha256']:
            raise ValueError('候选范围变更')
        with Image.open(png) as image:
            raster = np.asarray(image)
        support = []
        for m in row['components']:
            y,x = np.nonzero(raster==m['component'])
            near = []
            for k,(px,py) in positions.items():
                distance = float(np.hypot(x-px,y-py).min())
                if distance<=MAX_PIXEL_DISTANCE:
                    near.append({'number':k,'distance_pixels':distance})
            support.append({'component':m['component'],'nearby_reported_numbers':near})
        sets = [{a['number'] for a in r['nearby_reported_numbers']} for r in support]
        if not all(len(s)==1 for s in sets):
            state = 'missing_or_ambiguous_positions'
        elif len(sets)==1:
            state = 'one_nearby_position'
        else:
            state = 'shared_position' if sets[0]==sets[1] else 'distinct_positions'
        rows.append({**record,'state':state,'issued_utc':source['issued_utc'],'components':support})
    atomic_json(output/'rows.json',rows)
    result = {'state':'completed','hours_review_sha256':digest(hourly/'summary.json'),'cutoff_pixels':MAX_PIXEL_DISTANCE,
              'groups':{k:dict(Counter(r['state'] for r in rows if r['kind']==k)) for k in ('review','gained','lost')},
              'rows_sha256':digest(output/'rows.json'),'code_sha256':digest(__file__),
              'test_accessed':False,'used_for_prediction':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','frozen','physical','hourly','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
