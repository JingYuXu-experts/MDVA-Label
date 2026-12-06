"""The research merge must never swallow two independently sized candidates."""

import numpy as np
from scipy.ndimage import label

from mdva.training.ar_protected_merge import gate, protect_join


def test_large_pair_is_preserved_but_small_satellite_can_join():
    base = np.zeros((30, 35), dtype=bool)
    base[2:6, 2:6] = True
    base[2:6, 8:12] = True
    base[15:19, 20:24] = True
    base[17, 27] = True
    expanded = base.copy()
    expanded[3, 6:8] = True
    expanded[17, 24:27] = True
    protected = protect_join(base, expanded, anchor_area=10)
    assert np.all(protected[base])
    assert label(protected)[1] == 3
    assert not protected[3, 6:8].any()
    assert protected[17, 24:27].all()


def test_improved_recall_cannot_hide_increased_unmatched_candidates():
    base = {'unmatched_references': 100, 'unmatched': 200}
    assert gate(base, {'unmatched_references': 90, 'unmatched': 200})
    assert not gate(base, {'unmatched_references': 85, 'unmatched': 201})
