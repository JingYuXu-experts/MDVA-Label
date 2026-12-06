"""Find independent quiet-window review candidates without reading image pixels."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

from .ar_blind_metadata import inspect_notice
from .ar_quiet_window_audit import classify_pair
from .datasets import read_frozen
from .durable import atomic_json
from .forecast_srs_availability import lookup_day, utc
from .journal import read
from .runtime import digest, now, output_path


YEARS = ('2018','2019','2020')
IMAGES_PER_YEAR = 20
DAY_BUFFER = 3


def select(rows, excluded, raw_sha):
    annotated = [r for r in rows if r['category']=='AR' and r.get('mask_uri')]
    known = {date.fromisoformat(r['date']) for r in annotated if r.get('date')}
    known.update(date.fromisoformat(day) for day in excluded)
    protected = {day+timedelta(days=offset) for day in known for offset in range(-DAY_BUFFER,DAY_BUFFER+1)}
    annotated_pixels = {r['pixel_sha256'] for r in annotated if r.get('pixel_sha256')}
    selected = []
    for year in YEARS:
        by_date = {}
        for row in sorted(rows,key=lambda r:r['uri']):
            if (row['category']!='AR' or not (row.get('date') or '').startswith(year)
                    or row['exclusions']!=['missing_or_invalid_mask'] or row.get('mask_uri') or row['noaa_ids']
                    or row['time_basis']!='tai_explicit' or row['instrument']!='HMI'
                    or not row.get('pixel_sha256') or row['pixel_sha256'] in annotated_pixels
                    or row['uri'] not in raw_sha or (row['width'],row['height'])!=(1024,1024)
                    or date.fromisoformat(row['date']) in protected):
                continue
            by_date.setdefault(row['date'],row)
        choices = [by_date[d] for d in sorted(by_date)]
        if len(choices)<IMAGES_PER_YEAR:
            raise ValueError('独立候选日期不足，需要重新登记抽样版本')
        for i in range(IMAGES_PER_YEAR):
            image = choices[(2*i+1)*len(choices)//(2*IMAGES_PER_YEAR)]
            selected.append({'date':image['date'],'uri':image['uri'],'time_utc':image['time_utc'],
                             'pixel_sha256':image['pixel_sha256'],'source_sha256':raw_sha[image['uri']]})
    return selected


def run(dataset, prior_quiet, output):
    output = output_path(output,dataset)
    old = read(prior_quiet)
    if old['test_accessed'] or old['calibration_accessed']:
        raise ValueError('必须提供已用开发期宁静筛查的冻结清单')
    rows = read_frozen(dataset,'segmentation-all.jsonl')
    hashes = {row['uri']:row['sha256'] for row in read_frozen(dataset,'source-files.jsonl')}
    samples = select(rows,[item['id'] for item in old['selection']],hashes)
    if len({r['pixel_sha256'] for r in samples})!=len(samples):
        raise ValueError('独立候选包含同源显示副本')
    plan = {'dataset_sha256':digest(dataset/'manifest-hashes.json'),'prior_quiet_policy_sha256':digest(prior_quiet),
            'code_sha256':digest(__file__),'date_buffer_days':DAY_BUFFER,'dates':samples,
            'selection_rule':'uniform relative index within each calendar year, before reading new notices or detector outputs',
            'scope':'alternate quiet-window metadata only; never the new 2025 positive blind set',
            'test_accessed':False,'hmi_payload_read':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('冻结日期或已用清单变化，使用新版本')
    atomic_json(path,plan)
    register = {r['date']:lookup_day(utc(r['time_utc'])) for r in samples}
    days = sorted({day+timedelta(days=i) for day in register.values() for i in (0,1)})
    cache = output/'srs'
    cache.mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        notices = dict(zip(days,pool.map(lambda day:inspect_notice(day,cache),days),strict=True))
    hits = []
    for image in samples:
        start = register[image['date']]
        before,after = (notices[start+timedelta(days=i)] for i in (0,1))
        hits.append({**image,'srs_state':classify_pair(utc(image['time_utc']),before,after),
                     'bulletins':[{k:v for k,v in n.items() if k!='raw'} for n in (before,after)],
                     'independent_pixel_review_required':True,'admitted_negative':False})
    atomic_json(output/'rows.json',hits)
    result = {'state':'metadata_only','total':len(hits),'screening':dict(Counter(r['srs_state'] for r in hits)),
              'quiet_candidates_by_year':dict(Counter(r['date'][:4] for r in hits if r['srs_state']=='srs_quiet_window')),
              'marked_false_alarm_eligible':0,'test_accessed':False,'hmi_payload_read':False,
              'protocol_sha256':digest(path),'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','prior-quiet','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
