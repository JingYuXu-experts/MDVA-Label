import numpy as np
from PIL import Image
import torch

from mdva.training.ar_weak_contrast_replay import remap_table
from mdva.training.ar_weak_view_finetune import MixedViews, remapped_row


def test_weak_remapping_occurs_before_resize_and_keeps_reference_pixels(tmp_path):
    image = np.tile(np.array([122,135,122,135],dtype=np.uint8), (4,1))
    path = tmp_path/'magnetogram.png'
    Image.fromarray(image).save(path)

    class FrozenData:
        rows = [{'uri':'synthetic'}]

        def source(self,uri):
            assert uri=='synthetic'
            return path

        def __getitem__(self,index):
            return {'image':torch.zeros(1,512,512),'semantic_mask':torch.ones(1,512,512)}

    lut = remap_table(2.)
    mixed = MixedViews(FrozenData(),lut,0)[0]
    original = MixedViews(FrozenData(),lut,1)[0]
    expected = np.asarray(Image.fromarray(image).point(lut).resize((512,512),Image.Resampling.BILINEAR))
    np.testing.assert_allclose(mixed['image'][0],expected.astype(np.float32)/255.)
    assert not original['image'].any()
    assert torch.equal(mixed['semantic_mask'],original['semantic_mask'])
    assert all(sum(remapped_row(i,j) for j in range(4))==2 for i in range(384))
