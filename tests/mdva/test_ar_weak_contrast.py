import numpy as np

from mdva.training.ar_missed_field_audit import field_stats, nearby_controls, proxy
from mdva.training.ar_weak_contrast_replay import remap_table, supported_addition


def test_field_comparison_retains_single_sign_and_explicit_missing_values():
    field = np.full((64,64), 12., dtype=np.float32)
    box = np.s_[24:40,24:40]
    mask = np.ones((16,16),dtype=bool)
    field[box] = 117
    stats = field_stats(field,mask,box)
    assert stats['local_p95_gain_gauss']==105
    assert proxy(stats,100)=={'either_sign':True,'both_signs':False}
    field[24:26,24:40] = np.nan
    assert field_stats(field,mask,box)['state']=='insufficient_finite_pixels'


def test_control_matches_geometry_with_unique_controls():
    misses = [{'uri':'b','area':100,'radius_fraction':.4},
              {'uri':'a','area':100,'radius_fraction':.4}]
    controls = [{'uri':'other','area':100,'radius_fraction':.7},
                {'uri':'b','area':150,'radius_fraction':.41},
                {'uri':'c','area':90,'radius_fraction':.33}]
    assert {p['miss']['uri']:p['control']['uri'] for p in nearby_controls(misses,controls)}=={'a':'c','b':'b'}


def test_weak_remap_preserves_intensity_order_symmetry_and_strong_values():
    for gain in (1.5,2.):
        lut = np.asarray(remap_table(gain))
        gray = np.arange(256)
        assert np.all(np.diff(lut)>=0)
        assert np.all(lut+lut[::-1]==255)
        assert np.array_equal(lut[np.abs(gray-127.5)>=24],gray[np.abs(gray-127.5)>=24])
        assert lut[135]>135 and lut[120]<120


def test_addition_preserves_original_regions_and_rejects_a_neighbor_or_unstable_region():
    base = np.zeros((24,24),dtype=bool)
    base[4:8,4:8] = True
    weak = np.zeros_like(base)
    weak[4:8,8:12] = True
    weak[4:8,16:20] = True
    weak[14:18,14:18] = True
    strong = weak.copy()
    strong[14:17,14:18] = False
    expected = base.copy()
    expected[4:8,16:20] = True
    np.testing.assert_array_equal(supported_addition(base,weak,strong),expected)
