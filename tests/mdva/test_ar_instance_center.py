import numpy as np
import pytest
from scipy.ndimage import label
import torch

from mdva.training.ar_instance_center import GRID, SIZE, ellipse, insert, objective, proposals, targets
from mdva.training.ar_three_view_global import missed_kind, optimum


def test_global_solver_can_keep_two_non_touching_candidates_over_one_broad_mask():
    assert optimum([0b110, 0b001, 0b001], [8, 5, 5]) == [1, 2]
    assert optimum([0b110, 0b001, 0b001], [12, 5, 5]) == [0]
    assert optimum([0, 0], [-1, 3]) == [1]


def test_miss_diagnosis_includes_exact_coverage_boundary():
    assert missed_kind(100, 0, False, 0) == 'no_pixel_overlap'
    assert missed_kind(100, 74, False, 74) == 'pooled_coverage_under_75'
    assert missed_kind(100, 75, False, 74) == 'only_pooled_views_cover_75'
    assert missed_kind(100, 75, False, 75) == 'fragmented_or_candidate_excess'
    assert missed_kind(100, 75, True, 75) == 'individual_match_exists'


def test_center_encoding_decodes_in_native_coordinates_and_rejects_collision():
    target = targets([(300, 240, 332, 264)])
    assert (target[0] == 1).sum() == 1
    assert np.allclose(target[1:, 31, 39], (np.log(4), np.log(3), .5, .5))
    logits = torch.full((1, 5, GRID, GRID), -10.)
    logits[0, :, 31, 39] = torch.tensor([4, *target[1:, 31, 39]])
    [(score, _, geometry)] = proposals(logits)
    assert score > .95
    assert geometry == pytest.approx((316, 252, 32, 24), abs=1e-5)
    with pytest.raises(ValueError, match='两个中心'):
        targets([(300, 240, 332, 264), (303, 240, 333, 264)])


def test_insert_preserves_original_components_and_native_pixel_bounds():
    base = np.zeros((SIZE, SIZE), dtype=bool)
    base[20:30, 20:30] = True
    spec = [(29, 25, 10, 10), (50, 25, 16, 10), (57, 25, 12, 10), (1, 1, 12, 12)]
    rows = [(.9, ellipse(*item), item) for item in spec]
    result, accepted = insert(base, rows, .5)
    assert result[base].all()
    assert label(result)[1] == 3
    assert [row['ellipse'] for row in accepted] == [spec[1], spec[3]]


def test_center_loss_backpropagates_with_no_foreground():
    output = torch.zeros((1, 5, GRID, GRID), requires_grad=True)
    loss = objective(output, torch.from_numpy(targets([])[None]))
    loss.backward()
    assert loss.isfinite()
    assert torch.isfinite(output.grad).all()
    assert torch.count_nonzero(output.grad[:, 1:]) == 0
