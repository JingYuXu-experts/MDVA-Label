import numpy as np

from mdva.training.ar_new_reference_overlap import geometry
from mdva.training.ar_new_reference_sharp import announced_ids, coverage


def assess(rectangle, field):
    domain = field.shape
    candidate = np.ones(domain,dtype=bool)
    y,x = np.indices(domain)
    return geometry(candidate,field,rectangle,{7:[11245]},candidate,np.stack((y,x)),field)


def test_duplicate_requires_spatial_agreement_and_preserves_other_noaa_identity():
    earlier = np.zeros((16,16),dtype=np.int32)
    earlier[:10] = 7
    field = np.tile(np.arange(16,dtype=np.float32),(16,1))
    result = assess(earlier,field)
    assert result['state']=='likely_existing_mask_duplicate'
    assert result['overlaps']==[{'mask_id':7,'noaa_ids':[11245],'fraction':.625}]
    uniform = np.zeros_like(field)
    assert assess(earlier,uniform)['state']=='insufficient_geometry_or_motion'


def test_distinct_stable_structure_stays_a_review_finding():
    field = np.tile(np.arange(16,dtype=np.float32),(16,1))
    earlier = np.zeros((16,16),dtype=np.int32)
    result = assess(earlier,field)
    assert result['state']=='structure_distinct_from_earlier_masks'
    assert result['old_any_reference_coverage']==0


def test_shared_noaa_numbers_and_different_coverage_denominators():
    assert announced_ids('12123, 12126,12129 MISSING')=={12123,12126,12129}
    patch = np.zeros((10,10),dtype=bool)
    patch[1:7,1:7] = True
    proposal = np.ones((3,3),dtype=bool)
    assert coverage(proposal,patch,(slice(2,5),slice(2,5)))=={'proposal_coverage':1.,'harp_coverage':.25,'overlap_pixels':9}
