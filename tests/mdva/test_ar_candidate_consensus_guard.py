import hashlib

import numpy as np
import pytest

from mdva.training.ar_candidate_consensus_guard import review_priority, teacher_votes
from mdva.training.ar_single_split_transfer import rejected
from mdva.training.durable import atomic_json
from mdva.web.training import reference_review_asset


def test_teacher_votes_require_shared_footprint_or_two_distinct_regions():
    reference = np.zeros((24,24), dtype=np.uint16)
    reference[8:12,4:8] = 1
    reference[8:12,11:15] = 2
    split = reference > 0
    join = split.copy()
    join[9,8:11] = True
    empty = np.zeros_like(join)
    support, pairs = teacher_votes(reference,[split,join,empty],[{'ids':[1,2]}])
    assert support == [1,1]
    assert pairs == {(1,2):{'same':1,'separate':1}}
    assert not rejected(pairs[(1,2)])
    assert rejected(teacher_votes(reference,[split,empty,empty],[{'ids':[1,2]}])[1][(1,2)])


def test_model_agreement_does_not_upgrade_observation_evidence():
    assert review_priority('no_reference_overlap',None,3) == 'model_agreement_only'
    assert review_priority('no_reference_overlap',{'status':'persistent_field_pending_identity'},0) == 'persistent_unassigned'
    assert review_priority('overlaps_multiple_references',None,0) == 'reference_boundary'


def test_review_artifacts_require_exact_catalog_identity(tmp_path):
    root = tmp_path/'recognition-improvement-20261118/ar-consensus-guard-01'
    sha = lambda text: hashlib.sha256(text).hexdigest()
    asset = root/'images/003.png'
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b'case')
    atomic_json(root/'summary.json',{'catalog_sha256':'identified'})
    atomic_json(root/'gallery.json',[{'asset':'images/003.png','asset_sha256':sha(b'case')}])
    atomic_json(root/'gallery-receipt.json',{'catalog_sha256':'identified',
        'assets_sha256':sha((root/'gallery.json').read_bytes())})
    assert reference_review_asset(tmp_path,'candidate-audit/images/003.png') == (b'case','image/png')
    with pytest.raises(FileNotFoundError):
        reference_review_asset(tmp_path,'candidate-audit/../../summary.json')
    asset.write_bytes(b'changed')
    with pytest.raises(ValueError):
        reference_review_asset(tmp_path,'candidate-audit/images/003.png')
