import numpy as np
from PIL import Image

from mdva.training.ar_polarity_equivariance import retain_arms,reverse_internal_polarity
from mdva.training.ar_polarity_pair_train import paired_summary
from mdva.training.ar_novel_noaa_cohort import hard_ids,match_rows
from mdva.training.ar_novel_noaa_train import summary
from mdva.training.recognition_approximate_audit import pair_regions


def test_signed_display_reversal_keeps_exterior_and_reverses_center():
    samples=np.full((1024,1024),20,dtype=np.uint8)
    samples[500:520,514:530]=210
    altered=np.array(reverse_internal_polarity(Image.fromarray(samples)))
    assert altered[1,1]==20
    assert altered[512,500]==235
    assert altered[510,520]==45


def test_reversed_support_cannot_touch_an_unrelated_candidate():
    base=np.zeros((140,140),dtype=np.uint16)
    base[50:70,50:60]=1
    base[50:70,64:72]=2
    revised=np.zeros_like(base)
    revised[50:70,50:64]=1
    result,_=retain_arms(base,revised,np.full(base.shape,220,dtype=np.uint8))
    np.testing.assert_array_equal(result['enlarge_supported'],base)
    np.testing.assert_array_equal(result['add_high_signal'],base)


def test_paired_summary_keeps_original_and_sensitivity_distinct():
    ref=np.array([[1,1,0,2,2]])
    baseline=pair_regions(ref>0,ref,'AR')
    native=pair_regions(ref==1,ref,'AR')
    reverse=pair_regions(ref==2,ref,'AR')
    result=paired_summary([{'baseline':baseline,'native':native,'reversed':reverse}])
    assert result['gained']==0 and result['lost']==1
    assert result['native_only_matches']==result['reversed_only_matches']==1


def test_weak_cohort_uses_measured_small_or_limb_facts():
    small={'noaa':12345,'area':200,'radius_fraction':.1,'state':'measured',
           'absolute_p95_gauss':170,'display_p95_distance_from_disk_median':10}
    assert hard_ids({'regions':[small]})=={12345}
    assert hard_ids({'regions':[{**small,'state':'no_registered_field'}]})==set()
    a={'date':'2015-01-01','regions':[small]}
    b={'date':'2014-01-01','regions':[small]}
    c={'date':'2015-03-01','regions':[small]}
    assert match_rows([a],[b,c])[0][1]==c


def test_novel_cohort_comparator_keeps_lost_reference_visible():
    ref=np.array([[1,1,0,2,2]])
    before=pair_regions(ref==1,ref,'AR')
    after=pair_regions(ref==2,ref,'AR')
    result=summary([{'production':before,'score':after}],'production')
    assert result['baseline']['matched']==result['score']['matched']==1
    assert result['gained']==result['lost']==1
