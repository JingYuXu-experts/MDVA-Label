import hashlib

import numpy as np
import pytest

from mdva.training.ar_trial_workbench import decode_runs, quality, trial_order
from mdva.training.durable import atomic_json
from mdva.web.training import reference_review_asset


def test_two_passes_preserve_each_frozen_first_method():
    names = [{'sample_id':'AR-01','first_method':'manual'}, {'sample_id':'AR-02','first_method':'assisted'}]
    assert trial_order(names) == [('AR-01','manual'),('AR-02','assisted'),('AR-01','assisted'),('AR-02','manual')]


def test_raster_codec_and_serious_miss_use_native_row_order():
    mask = decode_runs([6,3,16,1],size=5)
    assert np.array_equal(np.argwhere(mask),[[1,1],[1,2],[1,3],[3,1]])
    truth = mask.astype(np.uint16)
    truth[3,1:4] = 2
    result = quality(mask,truth)
    assert result['severe_misses']==1 and result['regions']['matched']==1
    for malformed in ([6,3,8,2],[False,3],[25,1],[6,0],[6,1,7,1]):
        with pytest.raises(ValueError):
            decode_runs(malformed,size=5)


def test_trial_images_require_an_exact_catalog_entry_and_digest(tmp_path):
    root = tmp_path/'recognition-improvement-20261118/ar-trial-workbench-01'
    image = root/'images/AR-01.jpg'
    image.parent.mkdir(parents=True)
    image.write_bytes(b'photograph')
    sha = lambda b: hashlib.sha256(b).hexdigest()
    atomic_json(root/'catalog.json',{'cases':[{'image':'images/AR-01.jpg','image_sha256':sha(b'photograph')}]})
    atomic_json(root/'summary.json',{'catalog_sha256':sha((root/'catalog.json').read_bytes())})
    assert reference_review_asset(tmp_path,'trial/images/AR-01.jpg') == (b'photograph','image/jpeg')
    with pytest.raises(FileNotFoundError):
        reference_review_asset(tmp_path,'trial/images/AR-99.jpg')
    image.write_bytes(b'changed')
    with pytest.raises(ValueError):
        reference_review_asset(tmp_path,'trial/images/AR-01.jpg')
