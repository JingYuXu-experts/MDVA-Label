from datetime import datetime

import numpy as np

from mdva.training import ar_anchored_published_shape as anchored
from mdva.training import ar_new_reference_intake as intake
from mdva.training.ar_published_shape import accept, around, published_mask
from scipy.ndimage import label


def test_published_shape_rejects_flat_or_missing_data():
    field = np.full((48,48),np.nan,dtype=np.float32)
    assert not published_mask(field).any()
    field[8:40,8:40] = 11.
    assert not published_mask(field).any()
    assert around(field,(24,24),40) is None


def test_published_shape_uses_signed_field_magnitude_and_not_invalid_pixels():
    y,x = np.ogrid[:48,:48]
    field = -160.*np.exp(-((y-22)**2+(x-25)**2)/30).astype(np.float32)
    field[:12] = np.nan
    result = published_mask(field)
    assert result[22,25]
    assert not result[:12].any()
    assert np.array_equal(result,published_mask(-field))


def test_external_shapes_can_replace_one_anchor_but_cannot_join_two():
    base = np.zeros((32,32),dtype=bool)
    base[8:12,8:12] = True
    base[8:12,16:20] = True
    first = (2850,(slice(8,12),slice(8,13)),np.ones((4,5),dtype=bool))
    bridge = (2851,(slice(8,12),slice(8,19)),np.ones((4,11),dtype=bool))
    out, actions = accept(base,[bridge,first],'safe_replace')
    assert actions==[{'number':2850,'action':'replaced'}]
    assert label(out)[1]==2
    assert out[base].all() and out.sum()==36


def test_anchored_refinement_never_touches_existing_neighbor(monkeypatch):
    mask = np.zeros((32,32),dtype=bool)
    mask[9:13,7:11] = True
    mask[9:13,14:18] = True

    def candidate(shape, field, _margin):
        y,x = np.nonzero(shape)
        if field[0,0]!=1:
            return None
        result = shape.copy()
        result[np.min(y):np.max(y)+1, np.max(x)+1:np.max(x)+4] = True
        return result

    monkeypatch.setattr(anchored,'candidate',candidate)
    out, changed = anchored.refine(mask,np.tile(np.arange(32),(32,1)),6)
    assert np.array_equal(out,mask)
    assert changed==[]


def test_new_number_selection_keeps_both_observation_dates_away_from_evaluation(monkeypatch,tmp_path):
    monkeypatch.setattr(intake,'read_frozen',lambda *_:[
        {'category':'AR','date':'2020-01-04','split':'validation','noaa_ids':[12500]},
        {'category':'AR','date':'2020-01-06','split':'train','noaa_ids':[12501]},
    ])
    reports = {'20200103':2502,'20200105':2501,'20200107':2503}

    def acquire(day,*_):
        return {'corrected_marker':False,'visible_regions':[{'short_noaa':reports[day.strftime('%Y%m%d')],
                'longitude_west_deg':50,'section':'I'}]}, b'', {'sha256':'mock'}

    monkeypatch.setattr(intake,'acquire',acquire)
    candidates,_ = intake.select(tmp_path,{'positive_review_rows':[],'quiet_review_rows':[]},
                                  {k+'SRS.txt':[] for k in reports},tmp_path,10,1)
    assert [(r['date'],r['noaa']) for r in candidates]==[('2020-01-07',12503)]
