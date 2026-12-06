import numpy as np

from mdva.training.ar_fits_weak_boundary_replay import protected_growth, reference_groups


def test_growth_preserves_neighbors_and_existing_pixels():
    original = np.zeros((40,40), dtype=np.uint16)
    original[10:20,10:20] = 1
    original[10:20,24:29] = 2
    alternates = np.zeros_like(original)
    alternates[10:20,10:24] = 1
    alternates[30:32,30:32] = 2
    result, actions = protected_growth(original, alternates)
    np.testing.assert_array_equal(result, original)
    assert not actions

    alternates[10:20,23] = 0
    result, actions = protected_growth(original, alternates)
    assert len(actions) == 1 and actions[0]['pixels'] == 30
    np.testing.assert_array_equal(result[original > 0], original[original > 0])
    assert not np.any(result[30:32,30:32])


def test_field_strata_use_native_ids_and_require_measured_pixels():
    reference = np.zeros((1024,1024), dtype=np.uint16)
    reference[510:516,510:516] = 913
    reference[513:519,938:944] = 1012
    field = np.full(reference.shape, 100.)
    field[reference == 1012] = np.nan
    groups = reference_groups(reference, field)
    assert groups == {'small':[913,1012], 'limb':[1012], 'weak':[913]}
