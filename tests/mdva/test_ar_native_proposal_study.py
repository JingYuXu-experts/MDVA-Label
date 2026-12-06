import numpy as np
import torch

from mdva.training.ar_native_proposal_study import LocalProposal, isolated_proposals, offsets


def test_partial_cell_detail_survives_native_branch():
    torch.manual_seed(17)
    model = LocalProposal().eval()
    left = torch.zeros((1,1,64,64))
    right = torch.zeros_like(left)
    radius = torch.zeros_like(left)
    left[...,32,32] = 1
    right[...,33,33] = 1
    with torch.inference_mode():
        before = model(left,radius,False)
        assert before.shape == left.shape
        torch.testing.assert_close(before,model(right,radius,False))
        assert not torch.equal(model(left,radius,True),model(right,radius,True))


def test_tiny_proposals_do_not_touch_old_candidates_or_enter_exterior():
    anchor = np.zeros((1024,1024),dtype=bool)
    anchor[500:510,500:520] = True
    p = np.zeros(anchor.shape,dtype=np.float32)
    p[510:514,503:508] = 1
    p[611:618,512:518] = 1
    p[4:9,500:520] = 1
    p[620:622,525:527] = 1
    result, additions, count = isolated_proposals(p,anchor,.65)
    assert count == 1 and additions.sum() == 42
    np.testing.assert_array_equal(result & ~anchor,additions)
    assert np.all(result[anchor])


def test_train_crops_are_stable_and_bounded_for_sparse_instance_ids():
    ref = np.zeros((1024,1024),dtype=np.uint16)
    ref[500:508,954:962] = 10201
    first = list(offsets(ref,np.random.default_rng(17)))
    assert first == list(offsets(ref,np.random.default_rng(17)))
    assert len(first) == 4
    for y,x in first[:3]:
        assert y.start % 4 == x.start % 4 == 0
        assert y.stop <= 1024 and x.stop <= 1024
        assert np.count_nonzero(ref[y,x]) == 64
