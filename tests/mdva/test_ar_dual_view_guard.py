import numpy as np

from mdva.training.ar_dual_view_guard import ARMS, FEATURES, apply_policy, candidates
from mdva.training.ar_dual_view_extent import expand


def test_extent_follows_supported_pixels_without_joining_or_unbounded_growth():
    base = np.zeros((36,36),dtype=bool)
    base[3:7,3:7] = True
    base[3:7,11:15] = True
    base[12:15,4:7] = True
    base[23:27,4:8] = True
    to_grow = np.zeros_like(base)
    to_grow[4,7:11] = True
    to_grow[13,7:18] = True
    to_grow[24,8:10] = True
    expected = base.copy()
    expected[24,8:10] = True
    kernel = np.ones((21,21),dtype=np.uint8)
    np.testing.assert_array_equal(expand(base,to_grow,kernel),expected)


def test_original_shape_cannot_join_a_different_enhanced_candidate():
    gray = np.full((32,32),127,dtype=np.uint8)
    original = np.zeros_like(gray,dtype=float)
    enhanced = np.zeros_like(original)
    original[5:9,4:12] = .9
    enhanced[5:9,6:9] = .9
    enhanced[5:9,12:15] = .9
    raw, bright, cases = candidates(gray,original,enhanced,np.ones((1,1),dtype=np.uint8))
    assert len(cases)==2
    assert cases[0]['other']==[1]
    assert cases[0]['alternative'] is None
    assert cases[1]['alternative'] is None
    assert raw.max()==1 and bright.max()==2


def test_review_candidates_remain_traceable_and_swapping_preserves_separation():
    original = np.zeros((32,32),dtype=float)
    enhanced = np.zeros_like(original)
    original[5:9,4:12] = .9
    enhanced[5:9,6:9] = .9
    enhanced[20:22,12:14] = .55
    raw, bright, cases = candidates(np.full((32,32),127,dtype=np.uint8),original,enhanced,
                                    np.ones((1,1),dtype=np.uint8))
    dim = len(FEATURES)
    policy = {'mean':[0.]*dim,'scale':[1.]*dim,'weights':[1.]+[0.]*(dim-1),'intercept':0.,'margin':.1,
              'cutoffs':{'enhanced_review':2.,'guarded_shape_review':2.}}
    masks, changes = apply_policy(raw,bright,cases,policy)
    assert tuple(masks)==ARMS
    assert changes['guarded_shape']['swapped']==[1]
    assert changes['guarded_shape_review']=={'swapped':[1],'deferred':[2]}
    assert masks['guarded_shape_review'].sum()==32
    assert masks['guarded_shape'].sum()==36
