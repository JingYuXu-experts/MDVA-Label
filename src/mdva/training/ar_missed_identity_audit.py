"""Read archived NOAA and continuum evidence for the frozen AR complete-miss cases."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from .ar_continuum_geometry import frame, read_native
from .ar_fits_display_bridge import allocate
from .ar_hmi_registration import fits_field
from .ar_srs_geometry_audit import load_coordinates
from .ar_three_view_continuum import local_measure
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .forecast_srs_availability import classify, fetch, lookup_day, parse_srs, utc
from .journal import read
from .runtime import digest, now, output_path


def srs_record(archive, observation, noaa, paired, region):
    if noaa is None:
        return {'state':'reference_identity_unavailable'}
    day = lookup_day(observation)
    prior = None
    nearby = []
    expected_state = 'archive_missing'
    for offset in (-1,0,1):
        dated = day+timedelta(days=offset)
        path = archive/dated.strftime('%Y%m%dSRS.txt')
        if not path.exists():
            continue
        sha = digest(path)
        if sha!=read(path.with_suffix('.source.json'),{}).get('sha256'):
            raise ValueError('NOAA 通报缓存指纹不符')
        raw = path.read_bytes()
        try:
            report = parse_srs(raw,dated,retain_beyond_limb=True)
        except ValueError as error:
            nearby.append({'day':dated.isoformat(),'sha256':sha,'state':'unreadable','reason':str(error)})
            if offset==0:
                expected_state = 'unreadable'
            continue
        state, located = classify(report,{'noaa':noaa},observation)
        if offset==0:
            expected_state = state
        record = {'day':dated.isoformat(),'sha256':sha,'state':state,
                  'published_utc':report['issued_utc'],'position':located}
        if offset==0 and state=='unique_visible_number_in_prior_report':
            prior = {**record,'state':'number_in_prior_report_unprojected'}
            if paired:
                source = paired['source']
                src = paired['folder']/source['filename']
                actual = utc(paired['observed_utc'])
                if (digest(src)!=source['sha256'] or utc(paired['time_utc'])!=observation
                        or abs((actual-observation).total_seconds())>60):
                    raise ValueError('同刻磁场原始记录身份不符')
                _, header = fits_field(src)
                xy = load_coordinates(raw,report,actual,header,paired['registration']).get(noaa%10000)
                if xy is not None:
                    x0,y0,x1,y1 = region['bbox_xyxy']
                    distance = float(np.hypot(xy[0]-(x0+x1)/2,xy[1]-(y0+y1)/2))
                    prior.update(state='position_projected',display_xy=xy,center_distance_pixels=distance)
        nearby.append(record)
    return {**(prior or {'state':'no_verified_number_in_expected_prior_report'}),'nearby_bulletins':nearby,
            'expected_prior_archive_state':expected_state}


def complete_archive(images, archive, out):
    previous = {lookup_day(utc(row['time_utc'])) for row in images}
    days = previous | {day+timedelta(days=n) for day in previous for n in (-1,1)}
    out.mkdir(parents=True,exist_ok=True)

    def retrieve(day):
        name = day.strftime('%Y%m%dSRS.txt')
        original, destination = archive/name,out/name
        if original.is_file():
            receipt = read(original.with_suffix('.source.json'),{})
            if digest(original)!=receipt.get('sha256'):
                raise ValueError('原归档通报指纹不一致')
            commit(destination,lambda stream:stream.write(original.read_bytes()))
            atomic_json(destination.with_suffix('.source.json'),receipt)
            return {'day':day.isoformat(),'state':'archived'}
        if day not in previous:
            return {'day':day.isoformat(),'state':'not_requested'}
        try:
            _,sha = fetch(day,out,retain_beyond_limb=True)
            return {'day':day.isoformat(),'state':'retrieved','sha256':sha}
        except (OSError,ValueError) as error:
            return {'day':day.isoformat(),'state':'upstream_unavailable','reason':str(error)}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(retrieve,sorted(days)))


def run(dataset, coverage, physical, continuum, exact, srs, output, fill_archives=False):
    report,shape,table = (read(path/'summary.json') for path in (coverage,continuum,exact))
    availability = read(exact/'validation-availability-summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (report,shape))
            or report['misses_sha256']!=digest(coverage/'misses.json')
            or read(coverage/'protocol.json')['manifest_sha256']!=manifest
            or shape['pairs_sha256']!=digest(continuum/'pairs.json') or shape['manifest_sha256']!=manifest
            or shape['source_sha256']!=digest(exact/'summary.json')
            or availability['rows_sha256']!=digest(exact/'validation-availability.json')
            or table.get('test_accessed',False) or availability.get('test_accessed',False)):
        raise ValueError('只读取冻结开发案例与可核验的归档资料')
    source = SegmentationDataset(dataset,'AR','validation')
    pool,receipts = allocate(physical)
    entries = {row['uri']:row for row in source.rows}
    geometry = {row['uri']:row for row in read(continuum/'pairs.json') if row['split']=='validation'}
    samples = {row['image_uri']:row for row in read(exact/'validation-availability.json')}
    images = read(coverage/'misses.json')
    cases = []
    archive_receipts = None
    if fill_archives:
        archive = output/'srs'
        archive_receipts = complete_archive(images,srs,archive)
        atomic_json(output/'archive-receipts.json',archive_receipts)
        srs = archive
    for image in images:
        uri = image['uri']
        known = entries[uri]
        if image['time_utc']!=known['time_utc']:
            raise ValueError('旧开发观测时间变化')
        ref = np.load(source.source(known['mask_uri']),allow_pickle=False)
        pair = pool['validation'].get(uri)
        field = validate_field(pair) if pair else None
        alignment = geometry.get(uri,{})
        exact_pair = samples.get(uri,{})
        path = None
        if alignment.get('state')=='supported_display_pair':
            if (exact_pair.get('state')!='exact_source_available'
                    or alignment['aux_uri']!=exact_pair['continuum_uri'] or exact_pair['time_utc']!=known['time_utc']):
                raise ValueError('连续谱配对时刻或指纹不符')
            path = source.source(alignment['aux_uri'])
        continuum_gray = read_native(path) if path else None
        for region in image['regions']:
            x0,y0,x1,y1 = region['bbox_xyxy']
            patch = ref[y0:y1,x0:x1]==region['id']
            component = SimpleNamespace(box=(y0,y1,x0,x1),patch=patch,area=region['area'])
            same = {'state':alignment.get('state','continuum_missing')}
            if continuum_gray is not None and frame(continuum_gray) is not None:
                same = {**local_measure(continuum_gray,field,component),'source_sha256':digest(path),
                        'same_time_utc':exact_pair['time_utc'],'display_registration_only':True}
            cases.append({'case_id':region['case_id'],'uri':uri,'time_utc':known['time_utc'],
                          'reference_noaa':region['noaa'],'official_locations':srs_record(srs,utc(known['time_utc']),region['noaa'],pair,region),
                          'continuum':same,'case_state':'awaiting_independent_review'})
    if len(cases)!=24 or len({r['case_id'] for r in cases})!=24:
        raise ValueError('复核需覆盖全部24处固定案例')
    atomic_json(output/'rows.json',cases)
    compared = [r['official_locations']['center_distance_pixels'] for r in cases
                if r['official_locations']['state']=='position_projected']
    result = {'state':'completed','cases':24,'by_srs_state':dict(Counter(r['official_locations']['state'] for r in cases)),
              'prior_archive_states':dict(Counter(r['official_locations'].get('expected_prior_archive_state',
                                              'unavailable') for r in cases)),
              'by_continuum_state':dict(Counter(r['continuum']['state'] for r in cases)),
              'srs_projected_within_12px':sum(v<=12 for v in compared),'srs_projected_pairs':len(compared),
              'physical_sources':receipts,'archive_receipts':archive_receipts,
              'scope':'The archived prior report records NOAA number and an approximate position. A missed label or active-region boundary still requires independent review.',
              'test_accessed':False,'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','coverage','physical','continuum','exact','srs','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    parser.add_argument('--fill-archives',action='store_true')
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
