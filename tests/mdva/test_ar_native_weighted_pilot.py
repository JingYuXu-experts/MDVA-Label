import numpy as np
import torch

from mdva.training.ar_native_weighted_pilot import decision, diagnose_regions, loss_value, training_tiles
from mdva.training.recognition_approximate_audit import pair_regions


def test_tile_weights_use_full_instance_size_and_retain_negative_pixels():
    source = np.zeros((1024,1024),dtype=np.uint8)
    reference = np.zeros_like(source,dtype=np.uint16)
    reference[190:210,190:210] = 1
    reference[321:327,315:320] = 2
    tiles = list(training_tiles(source,reference))
    assert tiles
    assert {int(value) for _,target,weights in tiles for value in np.unique(weights[target])}=={2,4}
    assert all(np.all(weights[~target]==1) for _,target,weights in tiles)


def test_weighted_loss_learns_empty_background_and_emphasizes_small_positive_pixels():
    y = torch.tensor([[[[0.,1.]]]])
    logits = torch.zeros_like(y,requires_grad=True)
    plain = torch.autograd.grad(loss_value(logits,y,torch.ones_like(y)),logits)[0]
    weights = torch.tensor([[[[1.,4.]]]])
    emphasized = torch.autograd.grad(loss_value(logits,y,weights),logits)[0]
    assert emphasized[0,0,0,1]<plain[0,0,0,1]<0
    empty = torch.zeros_like(y)
    assert loss_value(logits,empty,torch.ones_like(y)).item()>0


def test_small_recall_gain_does_not_greenlight_a_large_increase_in_unmatched():
    old = {'unmatched_references':100,'unmatched':100}
    assert decision(old,{'unmatched_references':90,'unmatched':100})
    assert decision(old,{'unmatched_references':100,'unmatched':90})
    assert not decision(old,{'unmatched_references':90,'unmatched':101})
    assert not decision(old,{'unmatched_references':91,'unmatched':100})


def test_fragmented_coverage_is_tracked_separately_from_no_overlap():
    labels = np.zeros((32,32),dtype=np.uint8)
    labels[3:13,3:13] = 1
    labels[20:22,20:22] = 2
    mask = labels==1
    mask[8] = False
    metrics = pair_regions(mask,labels,'AR')
    errors = diagnose_regions(mask,labels,metrics)
    assert [row['reason'] for row in errors if 'reference' in row]==['fragmented_overlap','no_overlap']
