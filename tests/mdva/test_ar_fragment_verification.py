from datetime import datetime,timedelta,timezone

import numpy as np
from PIL import Image
import pytest
import torch

from mdva.training.ar_fragment_residuals import overlap_table
from mdva.training.ar_fragment_stability import intervals
from mdva.training.ar_prior_day_opportunity import prior_evidence
from mdva.training.ar_prior_day_replay import proposals
from mdva.training.ar_input_domain_pair import InferenceDomainImages
from mdva.training.ar_unmatched_recheck import classify
from mdva.web.historical_hmi import fetch_native_magnetogram,inspect_hourly_header


def test_candidates_keep_nonconsecutive_reference_numbers_and_background_area():
    ref = np.array([[0,3,3],[0,0,8]])
    ids = np.array([[0,1,1],[0,1,2]])
    table = overlap_table(ids,ref,{})
    assert table['reference_ids']==[3,8]
    assert table['reference_areas']==[2,1]
    assert table['candidates'][0]['hits']==[2,0]
    assert table['candidates'][0]['area']==3


def test_identical_runs_have_zero_paired_difference():
    row={'references':3,'matched':2,'candidates':4,'unmatched':2}
    result = intervals([('2021-01-01',row,row),('2021-03-01',row,row)])
    assert result['precision_delta_95']==result['recall_delta_95']==[0,0]


def test_future_and_ambiguous_noaa_matches_cannot_support_previous_day():
    stamp = datetime(2021,1,2,tzinfo=timezone.utc)
    future = (stamp+timedelta(days=1),True,False)
    previous = (stamp-timedelta(days=1),True,False)
    assert prior_evidence({1:[future]},stamp,1,{1:1})=='no_prior_reference_in_window'
    assert prior_evidence({1:[previous,future]},stamp,1,{1:1})=='prior_matched'
    assert prior_evidence({1:[previous,previous]},stamp,1,{1:1})=='ambiguous_prior'


def test_identical_registered_frames_recover_only_disjoint_candidates():
    header = {'RSUN_OBS':960,'CRLT_OBS':4,'CRLN_OBS':127}
    reg = {'orientation':[1,-1],'adjustment_xy_scale':[0,0,1]}
    ids = np.zeros((1024,1024),dtype=np.uint16)
    ids[480:496,510:526] = 1
    ids[515:531,520:536] = 2
    field = np.broadcast_to(np.arange(1024,dtype=np.float32),ids.shape)
    frame = header,reg,field
    result = proposals(ids,frame,frame,0,ids==2)
    assert len(result)==1
    bounds,cut,evidence = result[0]
    assert np.array_equal(cut,ids[bounds]==1)
    assert cut.sum()==256
    assert evidence['signed_correlation']>.999


def test_domain_training_maps_native_pixels_before_resizing_and_preserves_instances(tmp_path):
    tile = np.zeros((1024,1024),dtype=np.uint8)
    tile[::2,::2]=255
    png = tmp_path/'magnet.png'
    Image.fromarray(tile).save(png)
    mask = torch.full((1,512,512),3,dtype=torch.int16)
    class Original:
        rows = [{'uri':'registered'}]
        def __getitem__(self,index):
            return {'semantic_mask':mask,'image':torch.zeros_like(mask)}
        def source(self,uri):
            return png
    lut = [0 if n<200 else 255 for n in range(256)]
    result = InferenceDomainImages(Original(),lut)[0]
    expected = Image.fromarray(tile).point(lut).resize((512,512),Image.Resampling.BILINEAR)
    np.testing.assert_array_equal(result['image'][0].numpy(),np.array(expected,dtype=np.float32)/255)
    assert result['semantic_mask'] is mask


def test_persistent_field_does_not_auto_assign_noaa_or_create_label():
    evidence = {'signed_correlation':.71}
    nearby = [{'number':2901,'pixel_distance':4.2}]
    assert classify(80,evidence,nearby,{2901})=='check_extent_of_known_region'
    assert classify(80,evidence,nearby,set())=='priority_independent_review'
    assert classify(80,evidence,[],set())=='persistent_field_pending_identity'
    assert classify(80,{},nearby,set())=='pending_review'


def test_hourly_metadata_uses_head_and_never_reads_pixels(monkeypatch):
    from email.message import Message
    from mdva.web import historical_hmi
    headers = Message()
    headers['Content-Type']='application/fits'
    class Reply:
        status=200
        def __enter__(self): return self
        def __exit__(self,*args): pass
    class Opener:
        def open(self,req,timeout):
            assert req.get_method()=='HEAD'
            response=Reply()
            response.headers=headers
            return response
    monkeypatch.setattr(historical_hmi,'build_opener',lambda *args:Opener())
    assert inspect_hourly_header('20210101_120000')['state']=='fits_http_available'
    with pytest.raises(ValueError):
        fetch_native_magnetogram('https://example.com/magnetogram.fits')
