import numpy as np
from scipy.ndimage import label

from mdva.training.ar_seeded_extent import seeded_growth


def test_growth_keeps_distinct_candidates_and_rejects_isolated_support():
    base = np.zeros((9,16),dtype=bool)
    base[2,2] = base[2,6] = base[6,11] = True
    support = np.zeros_like(base)
    support[2,3:6] = True
    support[6,12:14] = True
    support[6,2:4] = True

    result = seeded_growth(base,support)

    assert label(result)[1]==3
    assert not result[2,3:6].any()
    assert result[6,11:14].all()
    assert not result[6,2:4].any()
