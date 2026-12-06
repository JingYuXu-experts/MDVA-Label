import numpy as np
import torch

from mdva.training.ar_hard_background import small_references
from mdva.training.ar_hard_background_evidence import AWAY, stage
from mdva.training.ar_hard_background_extent import support
from mdva.training.ar_small_extent_training import outline_support
from mdva.training.ar_small_extent_guard import Rule, choose, proposal, replace
from mdva.training.ar_instance_guard import components
from mdva.training.ar_three_view_select import as_mask


def test_small_reference_is_not_found_by_an_overwide_outline():
    reference = np.zeros((40, 40), dtype=np.int16)
    reference[12:22, 12:22] = 1
    raster = np.zeros_like(reference)
    raster[7:27, 7:27] = 1
    scores = np.zeros_like(reference, dtype=float)
    scores[raster == 1] = .42
    scores[reference == 1] = .68
    identifier = small_references(reference, [], {'1': 100})
    result, = support(scores, raster, reference, identifier)
    assert result['cause'] == 'candidate_outline_too_wide'
    assert result['covered_reference_fraction'] == 1.0
    assert result['reference_fraction_of_candidate'] == .25
    assert .65 in {r['cutoff'] for r in result['passing_local_cores']}
    assert .70 not in {r['cutoff'] for r in result['passing_local_cores']}


def test_zero_overlap_does_not_become_a_boundary_error():
    reference = np.zeros((40, 40), dtype=np.int16)
    reference[2:12, 2:12] = 1
    raster = np.zeros_like(reference)
    raster[20:30, 20:30] = 1
    identifier = small_references(reference, [], {'1': 100})
    result, = support(np.ones_like(reference, dtype=float), raster, reference, identifier)
    assert result['cause'] == 'no_overlap'
    assert not result['passing_local_cores']


def test_missing_neighbor_and_sustained_structure_never_confirm_background():
    candidate = {'role': AWAY}
    support_before = {'candidate_box': {'signed_correlation': .71}}
    support_after = {'candidate_box': {'signed_correlation': .60}}
    assert stage(candidate, {'-12': support_before}) == 'unresolved_background_candidate'
    assert stage(candidate, {'-12': support_before, '12': support_after}) == 'repeated_magnetic_structure_pending_review'
    assert stage({'role': 'small_reference_missed'}, {}) == 'existing_small_reference'


def test_small_outline_loss_leaves_other_regions_and_label_boundary_exempt():
    target = torch.zeros((2, 1, 40, 40),dtype=torch.int64)
    target[0,0,12:16,12:16] = 1
    target[0,0,12:25,22:35] = 2
    ring = outline_support(target)
    assert ring[0,0,12,8]
    assert not ring[0,0,12,11]
    assert not ring[0,0,12,13]
    assert not ring[0,0,12,20]
    assert not ring[0,0,12,23]
    assert not ring[1].any()


def test_compact_replacement_cannot_merge_or_add_an_activity_region():
    base = np.zeros((1024,1024),dtype=bool)
    base[20:40,20:40] = True
    base[20:45,46:71] = True
    first, second = components(base)
    scores = np.zeros_like(base,dtype=float)
    scores[24:37,24:37] = .80
    scores[24:37,37:50] = .80
    candidate = proposal(first,scores,np.ones_like(scores),.70)
    assert candidate.area == 13*16
    rule = Rule('small_extent',.70,.20)
    output,actions = replace([first,second],{(0,rule.source,rule.cutoff):candidate},rule)
    mask = as_mask(output)
    assert len(components(mask)) == 2
    assert not (mask&~base).any()
    assert output[1] is second
    assert len(actions) == 1


def test_different_local_cores_do_not_authorize_replacing_an_anchor():
    mask = np.ones((40,40),dtype=bool)
    anchor, = components(mask)
    values = np.zeros(mask.shape)
    values[5:16,5:16] = values[20:31,20:31] = .95
    assert proposal(anchor,values,np.ones(mask.shape),.65) is None


def test_rule_with_fewer_small_matches_does_not_pass_the_hold_gate():
    base = {'matched': 10, 'unmatched': 11}
    good, bad = Rule('small_extent',.50,.20), Rule('small_extent',.50,.35)
    results = {
        good.key: {'score': {'matched': 10, 'unmatched': 11}, 'small_before':2,'small_after':2,'actions':2,'lost':1},
        bad.key: {'score': {'matched': 13, 'unmatched': 8}, 'small_before':2,'small_after':1,'actions':3,'lost':1},
    }
    assert choose([good,bad],results,base)==(good,True)
