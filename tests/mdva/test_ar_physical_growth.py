import numpy as np

from mdva.training.ar_physical_growth import growth


def test_contested_growth_rolls_back_both_candidates():
    labels = np.zeros((20, 20), dtype=np.uint16)
    labels[8:10, 4:6] = 1
    labels[8:10, 12:14] = 2
    field = np.full(labels.shape, 30.)
    actual, conflicts = growth(labels, None, field, 10, 4)
    assert conflicts == [1, 2]
    assert np.array_equal(actual, labels)


def test_strong_single_pixel_does_not_seed_expansion():
    labels = np.zeros((20, 20), dtype=np.uint16)
    labels[8, 8] = 1
    actual, _ = growth(labels, None, np.full(labels.shape, -100.), 10, 4)
    assert np.array_equal(actual, labels)
