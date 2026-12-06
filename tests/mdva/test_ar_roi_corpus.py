import numpy as np

from mdva.training.ar_roi_corpus import GRID,crop_roi,generate
from mdva.training.ar_roi_evaluate import adopt


def test_local_crop_keeps_native_pixels_at_edge_without_padding():
    result = crop_roi((slice(6,10),slice(248,252)),(256,256))
    assert result==(slice(0,132),slice(124,256))
    assert crop_roi((slice(0,200),slice(0,10)),(1024,1024)) is None


def test_partial_candidate_uses_specific_reference_instance_as_target():
    shape = (256,256)
    probability = np.zeros(shape,dtype=np.float32)
    probability[80:84,80:83] = .9
    probability[130:138,135:144] = .9
    reference = np.zeros(shape,dtype=np.int32)
    reference[79:88,75:86] = 41
    reference[90:92,83:85] = 7
    crops,cases = generate(np.full(shape,128,dtype=np.uint8),probability,reference,np.ones((1,1),dtype=np.uint8))
    assert crops.shape==(1,4,GRID,GRID)
    assert len(cases)==1 and cases[0]['reference']==41 and cases[0]['cropped_reference_coverage']==1
    assert cases[0]['original_reference_coverage']==12/99
    assert 0 < crops[0,2].sum() < crops[0,3].sum()


def test_refinement_rejects_another_candidate_and_accepts_a_connected_extension():
    raster = np.zeros((32,32),dtype=np.int32)
    raster[8:12,8:12] = 1
    raster[8:12,17:21] = 2
    patch = np.s_[4:24,4:24]
    anchor = raster[patch]==1
    trial = anchor.copy()
    trial[4:8,8:13] = True
    assert adopt(raster,patch,1,anchor,trial)=='would_touch_neighbor'
    assert (raster==1).sum()==16
    trial = anchor.copy()
    trial[4:8,8:10] = True
    assert adopt(raster,patch,1,anchor,trial)=='adapted'
    assert (raster==1).sum()==24 and (raster==2).sum()==16
