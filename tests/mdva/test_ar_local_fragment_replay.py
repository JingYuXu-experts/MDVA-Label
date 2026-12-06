import numpy as np
from scipy.ndimage import label

from mdva.training.ar_local_fragment_replay import bridges, combine
from mdva.training.ar_fragment_transfer import disjoint_fallback


def test_only_the_gap_between_two_fragments_is_filled():
    base = np.zeros((72,72),dtype=bool)
    base[32:38,12:19] = True
    base[32:38,24:31] = True
    p = np.full(base.shape,.35)
    raster,edges = bridges(base,p,p,None)
    output,actions = combine(raster,edges['prediction'],8,'prediction')
    assert len(actions)==1
    assert label(output)[1]==1
    assert (output | base == output).all()
    assert int((output&~base).sum())==5
    assert not edges['field']


def test_original_confirmed_candidates_are_not_joined():
    base = np.zeros((90,90),dtype=bool)
    base[20:56,12:29] = True
    base[20:56,34:51] = True
    p = np.full(base.shape,.95)
    _,edges = bridges(base,p,p,None)
    assert not edges['distance']


def test_a_pair_cannot_absorb_a_third_fragment():
    base = np.zeros((88,88),dtype=bool)
    base[31:38,15:22] = True
    base[31:38,27:32] = True
    base[31:38,37:43] = True
    p = np.full(base.shape,.70)
    raster,edges = bridges(base,p,p,None)
    output,events = combine(raster,edges['distance'],24,'distance')
    assert len(events)==1
    assert label(output)[1]==2


def test_fallback_preserves_primary_and_keeps_only_disjoint_joins():
    primary = {'identities':[1,2],'path':[[20,25],[20,26]]}
    shared = {'identities':[2,3],'path':[[21,42]]}
    contact = {'identities':[4,5],'path':[[21,26]]}
    separate = {'identities':[6,7],'path':[[24,26]]}
    assert disjoint_fallback([primary],[shared,contact,separate])==[primary,separate]
