import numpy as np
from scipy.ndimage import label

from mdva.training.ar_supported_instance_split import agree, marker_options, partition
from mdva.training.ar_sharp_split_identity import relation


def test_repeated_separate_regions_split_without_extending_parent():
    parent = np.zeros((80,80),dtype=np.uint16)
    parent[20:60,12:66] = 1
    two = parent>0
    two[:,37:40] = False
    options=marker_options(parent,[two,two,parent>0])[1]
    assert len(options)==2
    region=parent[20:60,12:66]>0
    final=partition(region,agree(options,2))
    assert final is not None and label(final)[1]==2
    assert np.all(region[final]) and final.sum()>=.96*region.sum()


def test_no_consensus_across_plausible_but_different_cuts():
    a=np.zeros((40,50),dtype=bool)
    a[:,:20]=True
    b=np.zeros_like(a)
    b[:,30:]=True
    c=np.zeros_like(a)
    c[:16,:]=True
    d=np.zeros_like(a)
    d[24:,:]=True
    assert agree([[a,b],[c,d]],2) is None


def test_shared_sharp_rule_needs_unique_support_for_both():
    a={'harp':'2000','candidate_fraction':.50}
    b={'harp':'3000','candidate_fraction':.95}
    weak={'harp':'3000','candidate_fraction':.49}
    assert relation([[a],[a,weak]])=='same_track'
    assert relation([[a],[b]])=='separate_tracks'
    assert relation([[a,b],[a]])=='one_or_both_unresolved'
    assert relation([[a],[weak]])=='one_or_both_unresolved'
