"""Check availability for fixed AR blind dates without opening magnetogram pixels."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from mdva.web.historical_hmi import inspect_hourly_header

from .ar_quiet_window_audit import classify_pair
from .datasets import read_frozen
from .durable import atomic_json
from .forecast_srs_availability import fetch
from .journal import read
from .runtime import digest, now, output_path


def inspect_header(day):
    return inspect_hourly_header(day.strftime('%Y%m%d_120000'))


def inspect_notice(day, cache):
    try:
        report,sha = fetch(day,cache,retain_beyond_limb=True)
        raw = (cache/day.strftime('%Y%m%dSRS.txt')).read_bytes()
        return {'date':day.isoformat(),'state':'ready','report':report,'sha256':sha,'raw':raw}
    except (OSError,ValueError) as exc:
        code = getattr(exc,'code',None)
        if code is not None:
            return {'date':day.isoformat(),'state':'not_found' if code==404 else 'unavailable','http_status':code}
        return {'date':day.isoformat(),'state':'unavailable','error':str(exc)}


def run(dataset, intake, output):
    output = output_path(output,dataset)
    frozen = read(intake)
    if frozen['test_opened'] or frozen['admitted_samples']['AR']:
        raise ValueError('只允许核对封存且尚未纳入标注样本的候选日期')
    days = [date.fromisoformat(row['date_utc']) for row in frozen['slots'] if 'AR' in row['categories']]
    if len(days)!=len(set(days)) or days!=sorted(days):
        raise ValueError('候选日期重复或顺序改变')
    # Read only identifiers and timestamps of earlier frozen samples; do not
    # resolve source paths or open image/mask assets from any split.
    prior = [r for r in read_frozen(dataset,'segmentation-ready.jsonl') if r['category']=='AR' and r['eligible']]
    last = max(date.fromisoformat(r['date']) for r in prior)
    known = {i%10000 for r in prior for i in r['noaa_ids'] if isinstance(i,int) and i>0}
    plan = {'intake_sha256':digest(intake),'manifest_sha256':digest(dataset/'manifest-hashes.json'),
            'code_sha256':digest(__file__),'nominal_hmi_time_tai':'12:00:00','last_legacy_ar_date':str(last),
            'files_to_read':['NOAA bulletin text','HMI HTTP HEAD metadata'],'hmi_payload_read':False,
            'predictions_used':False,'proper_masks_present':False,'test_accessed':False}
    plan_path = output/'protocol.json'
    if plan_path.exists() and read(plan_path)!=plan:
        raise ValueError('候选日期、观测时刻或清单变更须另建版本')
    atomic_json(plan_path,plan)
    cache = output/'srs'
    cache.mkdir(exist_ok=True)
    next_days = sorted({day+timedelta(days=offset) for day in days for offset in (0,1)})
    with ThreadPoolExecutor(max_workers=6) as pool:
        notices = dict(zip(next_days,pool.map(lambda d:inspect_notice(d,cache),next_days),strict=True))
        headers = dict(zip(days,pool.map(inspect_header,days),strict=True))
    rows = []
    for day in days:
        previous,after = notices[day],notices[day+timedelta(days=1)]
        # Midday observation falls after this day's morning bulletin and before the next.
        approximate_utc = datetime.combine(day,datetime.min.time(),timezone.utc)+timedelta(hours=11,minutes=59)
        quiet = classify_pair(approximate_utc,previous,after)
        # Short identifiers constitute a conservative warning, not proof that
        # the underlying NOAA full ID or observed feature is the same.
        repeated = {r['short_noaa'] for bulletin in (previous,after)
                    for r in bulletin.get('report',{}).get('visible_regions',[])} & known
        rows.append({'candidate_date':day.isoformat(),'after_legacy_calendar':day>last,
                     'delta_from_last_legacy_observation_days':(day-last).days,
                     'hmi':headers[day],'quiet_screening':quiet,'legacy_noaa_modulo_warning':sorted(repeated),
                     'notices':[{k:v for k,v in n.items() if k!='raw'} for n in (previous,after)],
                     'admitted':False,'independent_review_required':True})
    atomic_json(output/'rows.json',rows)
    result = {'state':'metadata_only','requested_slots':len(days),'retrieved_utc':now(),
              'after_legacy_calendar':sum(r['after_legacy_calendar'] for r in rows),
              'available_hmi_http_headers':sum(r['hmi']['state']=='fits_http_available' for r in rows),
              'hmi_http_states':dict(Counter(h['state'] for h in headers.values())),
              'notice_states':dict(Counter(n['state'] for n in notices.values())),
              'quiet_screening':dict(Counter(r['quiet_screening'] for r in rows)),
              'legacy_warning_slots':sum(bool(r['legacy_noaa_modulo_warning']) for r in rows),
              'admitted':0,'independent_reference_reviewed':0,'hmi_payload_read':False,'test_accessed':False,
              'protocol_sha256':digest(plan_path),'rows_sha256':digest(output/'rows.json')}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','intake','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
