import numpy as np
import torch

from mdva.training.ar_grouping_capacity import rescue
from mdva.training.ar_island_identity import evaluate_groups,identity_map
from mdva.training.ar_piece_coverage_train import piece_grid,piece_loss
from mdva.training.ar_safe_island_pairing import examples,features_with_context


def test_rescue_counts_disjoint_matches_and_protects_established_candidate():
    table={
        'reference_ids':[7,13], 'reference_areas':[100,100],
        'candidates':[{'area':80,'hits':[80,0]},{'area':40,'hits':[0,40]},
                      {'area':40,'hits':[0,40]},{'area':90,'hits':[0,0]}],
        'baseline':{'matching_regions':[{'candidate':1,'reference':7}]},
    }
    assert [r['pieces'] for r in rescue(table,4)]==[(2,3)]
    after=evaluate_groups(table,[(2,3)])
    assert after['matched']==2
    before=np.array([[1,0,2],[0,3,0],[0,0,4]])
    grouped=identity_map(4,[(2,3)])[before]
    assert grouped[0,2]==grouped[1,1]
    np.testing.assert_array_equal(grouped>0,before>0)


def test_pair_recovery_supervision_rejects_loss_of_matching_reference():
    table={
        'reference_ids':[7,13], 'reference_areas':[100,100],
        'candidates':[{'area':80,'hits':[80,0]},{'area':90,'hits':[0,0]},
                      {'area':40,'hits':[0,40]},{'area':40,'hits':[0,40]}],
    }
    table['baseline']=evaluate_groups(table,[])
    edges=[{'ids':[1,2],'features':[1.]*12},{'ids':[3,4],'features':[2.]*12}]
    labeled=list(examples([{'table':table,'edges':list(features_with_context(edges))}],utility_only=True))
    assert [score for _,score in labeled]==[0,1]
    assert all(len(features)==16 for features,_ in labeled)


def test_separate_piece_coverage_penalty_reaches_small_disconnected_piece():
    ids=np.zeros((20,20),dtype=np.int16)
    ids[3:8,3:8]=2
    ids[11:13,11:13]=2
    ids[18,18]=2
    ids[6:8,17:19]=7
    parts=piece_grid(ids)
    assert parts[3,3]>0 and parts[11,11]>0 and parts[3,3]!=parts[11,11]
    assert parts[18,18]==parts[6,17]==0
    base=torch.from_numpy(ids)[None,None]
    both=torch.from_numpy(np.stack((ids,parts)))[None]
    logits=torch.full((1,1,20,20),5.)
    logits[:,:,11:13,11:13]=-3.
    logits.requires_grad_()
    extra=piece_loss(logits,both,'instance_coverage')-piece_loss(logits,base,'instance_coverage')
    extra.backward()
    assert extra.item()>.05
    assert logits.grad[0,0,11,11]<0
    assert logits.grad[0,0,18,18]==0
