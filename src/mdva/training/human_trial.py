"""Import measured human trial pairs; never invent missing time/quality values."""
from pathlib import Path
import argparse
import csv
import json
import math
import statistics

from .durable import atomic_json
from .runtime import digest,now

FIELDS=['case_id','category','uri','operator_id','order','manual_seconds','assisted_seconds',
        'manual_quality_dice','assisted_quality_dice','manual_severe_misses','assisted_severe_misses','notes']


def template(cases,destination):
    if Path(destination).exists():raise ValueError('计时模板已存在，禁止覆盖人工记录')
    data=json.loads(Path(cases).read_text(encoding='utf-8'))
    with Path(destination).open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader()
        for row in data['cases']:
            writer.writerow({'case_id':row['sample_id'],'category':row['category'],'uri':row['uri']})


def analyze(source):
    with Path(source).open(encoding='utf-8-sig',newline='') as stream:rows=list(csv.DictReader(stream))
    return analyze_rows(rows,source,expected=60)


def analyze_rows(rows,source,expected):
    ids=[r['case_id'] for r in rows]
    if len(set(ids))!=len(ids):raise ValueError('试用图像重复')
    complete=[]
    for row in rows:
        columns=FIELDS[3:-1]
        if not all(row.get(k,'').strip() for k in columns):continue
        if row['order'] not in ('manual_first','assisted_first'):raise ValueError('顺序仅允许manual_first或assisted_first')
        values={k:float(row[k]) for k in FIELDS[5:-1]}
        if not all(math.isfinite(v) for v in values.values()):raise ValueError('计时和质量值必须有限')
        if any(values[k]<=0 for k in ('manual_seconds','assisted_seconds')):raise ValueError('耗时必须大于0')
        if any(not 0<=values[k]<=1 for k in ('manual_quality_dice','assisted_quality_dice')):raise ValueError('Dice应为0—1')
        if any(values[k]<0 or not values[k].is_integer() for k in ('manual_severe_misses','assisted_severe_misses')):raise ValueError('严重漏标数必须为非负整数')
        complete.append({**row,**values})
    result={'updated_utc':now(),'source_sha256':digest(source),'planned_images':len(rows),'completed_pairs':len(complete),
        'state':'pending_human_measurements','single_operator':len({r['operator_id'] for r in complete})<=1,
        'scope':'仅本次实际参与者与样本；顺序、熟悉度与质量参考需单独说明，不能推广为普遍提效',
        'quality_scores_independently_verified':False}
    if complete:
        manual=statistics.median(r['manual_seconds'] for r in complete)
        assisted=statistics.median(r['assisted_seconds'] for r in complete)
        result.update(median_manual_seconds=manual,median_assisted_seconds=assisted,
            paired_median_time_reduction=statistics.median(1-r['assisted_seconds']/r['manual_seconds'] for r in complete),
            median_time_reduction=1-assisted/manual,
            mean_quality_difference=statistics.mean(r['assisted_quality_dice']-r['manual_quality_dice'] for r in complete),
            severe_misses_difference=sum(r['assisted_severe_misses']-r['manual_severe_misses'] for r in complete))
    if len(complete)==len(rows)==expected:
        result['state']='measurements_complete_awaiting_quality_review'
        result['engineering_goal_met_by_submitted_values']=(result['median_time_reduction']>=.2
            and result['mean_quality_difference']>=0 and result['severe_misses_difference']<=0)
    return result


AR_FIXED_FIELDS = ('sample_id','uri','difficulty','first_method')
AR_VALUES = {'manual_seconds':'manual_seconds','assisted_seconds':'assisted_seconds',
             'manual_quality_dice':'final_manual_quality','assisted_quality_dice':'final_assisted_quality',
             'manual_severe_misses':'serious_miss_manual','assisted_severe_misses':'serious_miss_assisted'}


def analyze_ar(source,protocol,reference):
    """Use the fixed AR-only 30-image worksheet without modifying the original or inferring scores."""
    plan = json.loads(Path(protocol).read_text(encoding='utf-8'))
    if digest(reference)!=plan['csv_hash'] or plan['rows']!=30:
        raise ValueError('AR 试用清单身份改变')
    with Path(reference).open(encoding='utf-8-sig',newline='') as stream:
        frozen = list(csv.DictReader(stream))
    with Path(source).open(encoding='utf-8-sig',newline='') as stream:
        proposed = list(csv.DictReader(stream))
    if len(frozen)!=30 or len(proposed)!=30:
        raise ValueError('AR 试用保持已登记的30张图')
    allowed = {row['sample_id']:{key:row[key] for key in AR_FIXED_FIELDS} for row in frozen}
    seen, rows, missing_operator = set(), [], []
    for row in proposed:
        identifier = row['sample_id']
        if (identifier in seen or identifier not in allowed
                or {key:row[key] for key in AR_FIXED_FIELDS}!=allowed[identifier]):
            raise ValueError('图像、难度或试用顺序与冻结清单不同')
        seen.add(identifier)
        if row['first_method'] not in ('manual','assisted'):
            raise ValueError('试用顺序未登记')
        operator = row.get('operator_id','').strip()
        values = {target:row.get(field,'') for target,field in AR_VALUES.items()}
        if all(value.strip() for value in values.values()) and not operator:
            missing_operator.append(identifier)
        rows.append({'case_id':identifier,'category':'AR','uri':row['uri'],
                     'operator_id':operator,'order':row['first_method']+'_first',**values})
    result = analyze_rows(rows,source,expected=30)
    if result['completed_pairs']==0:
        result['single_operator'] = None
    result.update(trial='AR-30',protocol_sha256=digest(protocol),frozen_template_sha256=digest(reference),
                  submissions_missing_operator=missing_operator)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--input',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--template',action='store_true')
    p.add_argument('--ar-protocol',type=Path)
    p.add_argument('--frozen-template',type=Path)
    a=p.parse_args()
    if bool(a.ar_protocol)!=bool(a.frozen_template) or (a.template and a.ar_protocol):
        p.error('AR 30图分析须同时指定 --ar-protocol 和 --frozen-template')
    if a.template:
        template(a.input,a.output)
    else:
        result = analyze_ar(a.input,a.ar_protocol,a.frozen_template) if a.ar_protocol else analyze(a.input)
        atomic_json(a.output,result)
