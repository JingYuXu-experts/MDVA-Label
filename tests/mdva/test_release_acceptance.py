import csv
import json
import sqlite3

import pytest

from mdva.training.human_trial import AR_FIXED_FIELDS,AR_VALUES,FIELDS,analyze,analyze_ar,template
from mdva.training.runtime import digest
from mdva.web.monitor_acceptance import inspect


def test_blank_trial_never_claims_savings_and_preserves_operator_file(tmp_path):
    cases=tmp_path/'cases.json';cases.write_text(json.dumps({'cases':[{'sample_id':'a','category':'AR','uri':'x.jpg'}]}))
    target=tmp_path/'trial.csv';template(cases,target)
    result=analyze(target)
    assert result['completed_pairs']==0 and 'median_reduction_fraction' not in result
    assert result['state']=='pending_human_measurements'
    with pytest.raises(ValueError,match='禁止覆盖'):template(cases,target)


def test_partial_trial_and_invalid_quality_do_not_pass(tmp_path):
    target=tmp_path/'trial.csv'
    row={'case_id':'a','category':'AR','uri':'x','operator_id':'person1','order':'manual_first',
         'manual_seconds':'100','assisted_seconds':'70','manual_quality_dice':'.9','assisted_quality_dice':'.91',
         'manual_severe_misses':'0','assisted_severe_misses':'0'}
    def write(value):
        with target.open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader();writer.writerow(value)
    write(row);value=analyze(target)
    assert value['completed_pairs']==1 and not value['quality_scores_independently_verified']
    write({**row,'assisted_quality_dice':'NaN'})
    with pytest.raises(ValueError):analyze(target)


def test_ar_30_trial_accepts_measured_pairs_and_rejects_replacement_of_frozen_cases(tmp_path):
    reference, source, plan = (tmp_path/n for n in ('reference.csv','actual.csv','protocol.json'))
    cols = (*AR_FIXED_FIELDS,*AR_VALUES.values(),'operator_id')
    rows = [{'sample_id':f'AR-{i:02}','uri':f'{i}.jpg','difficulty':'固定','first_method':'manual'}
            for i in range(30)]

    def write(path,values):
        with path.open('w',encoding='utf-8-sig',newline='') as file:
            writer=csv.DictWriter(file,fieldnames=cols)
            writer.writeheader()
            writer.writerows(values)

    write(reference,rows)
    plan.write_text(json.dumps({'rows':30,'csv_hash':digest(reference)}))
    result=analyze_ar(reference,plan,reference)
    assert result['completed_pairs']==0 and result['single_operator'] is None
    measurements=dict(manual_seconds=100,assisted_seconds=70,final_manual_quality=.65,
                      final_assisted_quality=.68,serious_miss_manual=2,serious_miss_assisted=1,operator_id='actual')
    write(source,[{**row,**measurements} for row in rows])
    result=analyze_ar(source,plan,reference)
    assert result['state']=='measurements_complete_awaiting_quality_review'
    assert result['engineering_goal_met_by_submitted_values']
    assert not result['quality_scores_independently_verified']
    write(source,[{**rows[0],'first_method':'assisted'},*rows[1:]])
    with pytest.raises(ValueError,match='冻结清单不同'):
        analyze_ar(source,plan,reference)


def test_health_span_is_not_claimed_as_continuous_uptime(tmp_path):
    path=tmp_path/'monitor.sqlite';c=sqlite3.connect(path)
    c.executescript('CREATE TABLE health_sample(source TEXT,t REAL,error TEXT); CREATE TABLE document(payload TEXT);')
    c.executemany('INSERT INTO health_sample VALUES(?,?,?)',[('s',0,''),('s',8*86400,'timeout')]);c.commit();c.close()
    value=inspect(path)
    assert value['seven_day_record_span_reached'] and not value['continuous_uptime_verified']
    assert value['sources'][0]['check_success_fraction']==.5
