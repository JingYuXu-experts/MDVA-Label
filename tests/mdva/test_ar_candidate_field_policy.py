import numpy as np
import pytest

from mdva.training.ar_candidate_field_evidence import measured_field
from mdva.training.ar_candidate_field_policy import assess
from mdva.training.ar_instance_guard import components
from mdva.training.ar_protected_candidate_audit import classify, fragment_feasibility


def fixture():
    return {
        'reference_ids':[5], 'reference_areas':[100],
        'baseline':{'matched':1,'references':1,'outside_all_reference':1,
                    'matching_regions':[{'reference':5}]},
        'candidates':[{'area':130,'hits':[90],'outside_verified_disk':False},
                      {'area':40,'hits':[0],'outside_verified_disk':False}],
    }


def test_unmatched_candidate_only_moves_to_review_without_background_evidence():
    row = assess(fixture(),np.array([.91,.10]),.20)
    assert row['score']['matched']==1
    assert row['score']['unmatched']==0
    assert row['review']==[1]
    assert row['remaining_work']==1
    assert not row['confirmed_background']


def test_only_verified_background_reduces_remaining_work():
    data = fixture()
    data['candidates'][1]['outside_verified_disk'] = True
    row = assess(data,np.array([.91,.92]),.20)
    assert not row['review']
    assert row['remaining_work']==0
    assert row['confirmed_background']==[1]


def test_background_geometry_conflicting_with_reference_is_rejected():
    data = fixture()
    data['candidates'][0]['outside_verified_disk'] = True
    with pytest.raises(ValueError,match='冲突'):
        assess(data,np.array([.91,.10]),.20)


def test_limb_background_requires_both_calibrated_and_independent_frame_geometry():
    mask = np.zeros((1024,1024),dtype=bool)
    mask[502:520,992:1003] = True
    candidate, = components(mask)
    field = np.full(mask.shape,np.nan)
    gray = np.full(mask.shape,128)
    alignment = {'adjustment_xy_scale':[0.,0.,1.]}
    assert measured_field(candidate,field,gray,alignment,[465.,0.,0.])['outside_verified_disk']
    assert not measured_field(candidate,field,gray,alignment,[490.,0.,0.])['outside_verified_disk']
    assert not measured_field(candidate,field,gray,alignment,None)['outside_verified_disk']
    assert not measured_field(candidate,None,gray,None,None)['outside_verified_disk']


def test_fragment_audit_keeps_matched_anchors_out_of_merge_opportunities():
    row = {
        'reference_ids':[1,2],'reference_areas':[100,100],
        'baseline':{'matching_regions':[{'candidate':1,'reference':1}]},
        'candidates':[{'area':120,'hits':[85,20],'bbox':[10,20,10,30]},
                      {'area':50,'hits':[0,42],'bbox':[30,40,10,20]},
                      {'area':50,'hits':[0,38],'bbox':[43,48,10,20]}],
    }
    unmatched,missing = classify(row)
    assert {candidate['category'] for candidate in unmatched} == {'fragment_of_missed_reference'}
    assert missing[0]['category'] == 'fragmented_across_candidates'
    assert fragment_feasibility(row,missing)==[{'reference':2,'best_box_gap':3,'candidate_ids':[2,3]}]
