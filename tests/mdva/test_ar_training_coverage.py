import numpy as np

from mdva.training import ar_targeted_training as pairing
from mdva.training.ar_local_display_replay import transformed
from mdva.training.ar_targeted_report import paired_intervals
from mdva.training.ar_training_coverage import group_names, summarize


def test_weak_physical_regions_only_count_if_measured():
    base = {'area':220,'radius_fraction':.94,'display_p95_distance_from_disk_median':7.,'noaa':12772}
    measured = {**base,'state':'measured','absolute_p95_gauss':180.}
    absent = {**base,'state':'insufficient_finite_pixels'}
    assert 'weak_measured_small' in group_names(measured)
    assert 'weak_measured_small' not in group_names(absent)
    assert 'small_near_limb' in group_names(absent)
    records = [{'uri':'a','date':'2020-01-01','regions':[measured]},
               {'uri':'b','date':'2020-01-02','regions':[measured,absent]}]
    result = summarize(records,{'a':1,'b':1})
    assert result['small']['regions']==3
    assert result['small']['dates']==2
    assert result['small']['registered_noaa']==1
    assert result['small']['groups']==1


def test_local_display_does_not_change_off_disk_pixels():
    pixels = np.full((128,128), 130, dtype=np.uint8)
    pixels[48:55,48:55] = 120
    pixels[0] = 255
    background, gain = transformed(pixels,(45.,0.,0.),np.arange(256,dtype=np.uint8))
    assert np.array_equal(background[0],pixels[0])
    assert np.array_equal(gain[:,0],pixels[:,0])
    assert background[64,64]<pixels[64,64]
    assert gain[52,52] <= background[52,52]


def test_matching_changes_target_representation_without_changing_budget(monkeypatch):
    monkeypatch.setattr(pairing,'COMMON',6)
    monkeypatch.setattr(pairing,'CHANGED',3)
    rows = []
    for i in range(28):
        region = {'area':180 if i<8 else 900,'radius_fraction':.50,
                  'display_p95_distance_from_disk_median':20.,'state':'no_registered_field','noaa':11000+i}
        rows.append({'uri':str(i),'date':f'2014-01-{i+1:02d}','registered_field':False,'regions':[region]})
    groups = {r['uri']:i for i,r in enumerate(rows)}
    data = pairing.choose(rows,groups,17)
    a,b = (set(data['images'][name]) for name in pairing.ARMS)
    assert len(a)==len(b)==9
    assert a&b==set(data['common'])
    assert len(data['pairs'])==3
    assert all(p['stratum']==['2014',False,1] for p in data['pairs'])
    assert data['counts']['targeted']['small']>data['counts']['matched_control']['small']


def test_time_blocks_resample_differences_in_pairs():
    result = paired_intervals({1:[10,1],2:[20,2],3:[30,3]})
    assert result['paired_blocks']==3
    assert result['recall_difference_95pct']==[.1,.1]
