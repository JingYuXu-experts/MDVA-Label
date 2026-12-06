from mdva.web.model_study import ar_research_summary, summary
from mdva.training.durable import atomic_json
import hashlib

import pytest

from mdva.web.training import fragment_image


def test_fragment_case_only_serves_registered_unchanged_image(tmp_path):
    folder = tmp_path/'recognition-improvement-20261118/ar-local-fragment-review-01'
    image = folder/'images/001.png'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'example')
    atomic_json(folder/'cases.json',[{'asset':'images/001.png','asset_sha256':hashlib.sha256(b'example').hexdigest()}])
    assert fragment_image(tmp_path,'001')==b'example'
    with pytest.raises(ValueError):
        fragment_image(tmp_path,'../001')
    with pytest.raises(FileNotFoundError):
        fragment_image(tmp_path,'002')
    image.write_bytes(b'changed')
    with pytest.raises(ValueError):
        fragment_image(tmp_path,'001')


def test_study_separates_training_probe_from_validation_and_old_counts(tmp_path):
    root=tmp_path/'recognition-improvement-20261116'
    assert summary(tmp_path) is None
    atomic_json(root/'study.json',{'active_run':'probe-long','title':'16 training images'})
    atomic_json(root/'probe-long/status.json',{'state':'paused','completed_epoch':5,'formal':False})
    atomic_json(root/'probe-long/metrics.json',[{'epoch':5,'train_loss':.5,'validation':{'dice':.4},'seconds':2}])
    value=summary(tmp_path)
    assert value['status']['formal'] is False and value['history'][0]['dice']==.4
    atomic_json(root/'study.json',{'active_run':'../other'})
    assert summary(tmp_path) is None


def test_missing_study_process_is_not_reported_running(tmp_path):
    root=tmp_path/'recognition-improvement-20261116'
    atomic_json(root/'study.json',{'active_run':'development'})
    atomic_json(root/'development/status.json',{'state':'running','pid':999999999})
    assert summary(tmp_path)['status']['state']=='needs_verification'


def test_completed_budget_is_separate_from_failure_or_unexpected_pause(tmp_path):
    root=tmp_path/'recognition-improvement-20261116'
    atomic_json(root/'study.json',{'active_run':'regional-weighted'})
    atomic_json(root/'regional-decision.json',{'gate_passed':False})
    status={'state':'paused','completed_epoch':3,'reason':'本次运行epoch预算用尽'}
    atomic_json(root/'regional-weighted/status.json',status)
    result=summary(tmp_path)
    assert result['status']['state']=='completed_budget' and result['status']['raw_state']=='paused'
    atomic_json(root/'regional-weighted/status.json',{**status,'state':'failed'})
    assert summary(tmp_path)['status']['state']=='failed'


def test_paired_contrast_progress_reports_saved_checkpoints_across_arms(tmp_path):
    output = tmp_path / 'out'
    study = output / 'recognition-improvement-20261118/fl-local-contrast-01'
    atomic_json(study / 'protocol.json', {'arms': ['control', 'contrast'], 'budget_epochs_per_arm': 3})
    atomic_json(study / 'control/run/status.json', {'state': 'completed', 'completed_epoch': 3})
    atomic_json(study / 'control/run/metrics.json', [
        {'epoch': 3, 'train_loss': .1, 'validation': {'dice': .4}, 'seconds': 20},
    ])
    completed = summary(output)
    assert completed['active_run'] == 'control'
    assert completed['status']['state'] == 'completed_budget'
    assert completed['history'][0]['dice'] == .4
    atomic_json(study / 'contrast/run/status.json', {'state': 'running', 'completed_epoch': 1, 'pid': 999999999})
    checkpoint = summary(output)
    assert checkpoint['active_run'] == 'contrast'
    assert checkpoint['status']['state'] == 'needs_verification'
    assert checkpoint['status']['completed_epoch'] == 1


def test_ar_center_reports_completed_metrics_but_rechecks_unowned_training(tmp_path):
    root = tmp_path/'recognition-improvement-20261118'
    grouped = root/'ar-grouped-data-01'
    arms = ['25', '50', '100']
    atomic_json(grouped/'training-protocol.json', {'arm_order':arms,'epochs':4,'updates_per_epoch':40})
    atomic_json(grouped/'cohorts.json', {'split':'train','summary':{arm:{'images':int(arm)} for arm in arms}})
    focus = root/'ar-instance-center-pilot-01'
    atomic_json(focus/'progress.json', {'state':'training','epoch':4})
    assert ar_research_summary(tmp_path)['instance_center']['status']['state'] == 'needs_verification'
    atomic_json(focus/'progress.json', {'state':'completed'})
    atomic_json(focus/'summary.json', {'passes_gate':False})
    atomic_json(root/'ar-instance-center-review-01/summary.json', {'groups':{'no_pixel_overlap':{'references':24}}})
    report = ar_research_summary(tmp_path)['instance_center']
    assert report['status']['state'] == 'completed'
    assert report['result']['passes_gate'] is False
    assert report['missed_geometry']['references'] == 24
