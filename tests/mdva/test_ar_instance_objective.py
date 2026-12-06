import numpy as np
import pytest
import torch

from mdva.training.ar_instance_objective import loss, score_margins
from mdva.training.ar_instance_guard import components, protect
from mdva.training.ar_phase_replay import fusion, restore, translate


def test_shift_is_restored_without_wrap_and_invalid_edges_use_control():
    original = np.arange(64,dtype=np.float32).reshape((8,8))
    shifted = translate(original,2,-3)
    assert shifted[0,0]==original[0,3]
    assert shifted[-1,-1]==original[-3,-1]
    assert np.array_equal(restore(shifted,original,2,-3),original)
    support = restore(np.ones_like(shifted),np.zeros_like(original),2,-3)
    assert support.sum()==30


def test_views_do_not_keep_an_isolated_score_spike():
    single = np.array([[.95]],dtype=np.float32)
    low = np.array([[.10]],dtype=np.float32)
    _,middle,agreement = fusion([single,low,low,low,low])
    assert float(middle[0,0]) == pytest.approx(.1)
    assert float(agreement[0,0]) == pytest.approx(.1)
    _,_,agreement = fusion([single,single,single,low,low])
    assert float(agreement[0,0]) == pytest.approx(.95)


def test_coverage_loss_penalizes_missing_small_components_once_each():
    ref = torch.zeros((1,1,20,20),dtype=torch.int16)
    ref[:,:,2:10,2:10] = 1
    ref[:,:,14:16,14:16] = 8
    logits = torch.full(ref.shape,-6.)
    logits[ref==1] = 6.
    miss_small,_ = score_margins(logits,ref)
    logits[ref==1] = -6.
    logits[ref==8] = 6.
    miss_large,_ = score_margins(logits,ref)
    assert float(miss_small) == pytest.approx(float(miss_large))
    assert float(miss_small) > .30


def test_bridge_penalty_is_in_between_different_instances():
    ref = torch.zeros((1,1,20,20))
    ref[:,:,6:14,2:7] = 1
    ref[:,:,6:14,11:16] = 2
    logits = torch.full(ref.shape,-6.)
    logits[:,:,8:12,7:11] = 6.
    _,penalty = score_margins(logits,ref)
    assert float(penalty)>.1
    ref[ref==2] = 1
    _,none = score_margins(logits,ref)
    assert float(none)==0


def test_loss_backpropagates_through_an_empty_reference():
    logits = torch.zeros((2,1,32,32),requires_grad=True)
    value = loss(logits,torch.zeros_like(logits),'instance_coverage')
    value.backward()
    assert torch.isfinite(value)
    assert torch.isfinite(logits.grad).all()


def test_guard_does_not_join_two_anchors_and_needs_original_support_for_addition():
    initial = np.zeros((32,32),dtype=bool)
    initial[5:9,5:9] = True
    initial[5:9,14:18] = True
    detected = np.zeros_like(initial)
    detected[5:9,5:18] = True
    detected[20:24,5:9] = True
    detected[20:24,13:17] = True
    scores = np.zeros_like(initial,dtype=np.float32)
    scores[20:24,5:9] = .46
    found,actions = protect(components(initial),components(detected),scores,extra=True)
    assert len(found)==3
    assert [a['kind'] for a in actions]==['add']
    assert actions[0]['box']==[20,24,5,9]
