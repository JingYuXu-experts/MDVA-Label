from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from mdva.training.ar_reference_review_packet import SCHEMA,polygon_mask,stage
from mdva.training.durable import atomic_json
from mdva.training.journal import read
from mdva.training.runtime import digest
from mdva.web.training import reference_review_asset


def packet_fixture(tmp_path):
    root=tmp_path/'recognition-improvement-20261118/ar-reference-review-packet-01'
    sid='AR11629-20121214T115917Z'
    assets={}
    for kind,value in [('magnetogram',128),('valid',255)]:
        path=root/'observations'/sid/f'{kind}.png'
        path.parent.mkdir(parents=True,exist_ok=True)
        image=np.full((16,16),value,dtype=np.uint8)
        image[:,0]=0
        Image.fromarray(image).save(path)
        assets[kind]={'path':path.relative_to(root).as_posix(),'sha256':digest(path)}
    row={'id':sid,'noaa':11629,'utc':'2012-12-14T11:59:17+00:00','image_shape':[16,16],
         'source':{'sha256':'source'},'assets':assets}
    atomic_json(root/'catalog.json',{'role':'training_reference_review','test_accessed':False,'frames':[row]})
    atomic_json(root/'summary.json',{'catalog_sha256':digest(root/'catalog.json')})
    submission={'schema':SCHEMA,'catalog_sha256':digest(root/'catalog.json'),'reviewer':'qa-reviewer','decisions':[
        {'id':sid,'image_sha256':assets['magnetogram']['sha256'],'decision':'outline','identity_confirmed':True,
         'note':'case','polygons':[[[2,2],[4,2],[4,4],[2,4]],[[8,8],[10,8],[10,10]]]}]}
    return root,row,submission


def test_compound_review_is_partial_and_never_automatically_approved(tmp_path):
    root,row,value=packet_fixture(tmp_path)
    payload=tmp_path/'submission.json'
    atomic_json(payload,value)
    result=stage(root,payload,tmp_path/'isolated-staging')
    report=read(result['receipt'])
    entry=report['entries'][0]
    mask=np.load(Path(result['receipt']).parent/entry['mask'],allow_pickle=False)
    assert result['state']=='qa_import'
    assert mask.shape==(16,16) and mask[3,3] and mask[8,9] and not mask[6,6]
    assert entry['outside_mask_unknown'] and not entry['training_approved']
    assert report['approved_training_references']==0


def test_review_rejects_outside_pixels_and_wrong_image_fingerprint(tmp_path):
    root,row,value=packet_fixture(tmp_path)
    payload=tmp_path/'submission.json'
    value['decisions'][0]['polygons']=[[[0,2],[3,2],[3,5],[0,5]]]
    atomic_json(payload,value)
    with pytest.raises(ValueError,match='实测数据'):
        stage(root,payload,tmp_path/'staging')
    value['decisions'][0]['image_sha256']='wrong'
    atomic_json(payload,value)
    with pytest.raises(ValueError,match='观测图片'):
        stage(root,payload,tmp_path/'staging')
    assert not (tmp_path/'staging').exists()


def test_review_only_serves_recorded_display_assets(tmp_path):
    root,row,value=packet_fixture(tmp_path)
    asset=row['assets']['magnetogram']['path']
    assert reference_review_asset(tmp_path,asset)[1]=='image/png'
    with pytest.raises(FileNotFoundError):
        reference_review_asset(tmp_path,'../protocol.json')
    with pytest.raises(FileNotFoundError):
        reference_review_asset(tmp_path,row['assets']['valid']['path'])
    (root/asset).write_bytes(b'changed')
    with pytest.raises(ValueError):
        reference_review_asset(tmp_path,asset)


def test_no_zero_area_or_outside_outline():
    with pytest.raises(ValueError):
        polygon_mask([[[1,1],[2,2],[3,3]]],(10,10))
    with pytest.raises(ValueError):
        polygon_mask([[[2,2],[10,3],[4,8]]],(10,10))
