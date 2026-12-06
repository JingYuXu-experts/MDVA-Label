import numpy as np

from mdva.training import ar_hourly_review as review


def test_spatial_controls_preserve_provenance_and_use_different_locations(monkeypatch):
    center = np.s_[40:52,40:52]
    field = np.zeros((1024,1024),dtype=float)
    field[center] = np.linspace(-1.,1.,144).reshape((12,12))
    mask = np.zeros(field.shape,dtype=bool)
    mask[center] = True
    rng = np.random.default_rng(17)
    adjacent = rng.normal(size=field.shape)
    adjacent[center] = field[center]

    def identity(context, frame, y, x):
        return field[y,x],adjacent[y,x],x,y,np.ones(y.shape,dtype=bool)

    monkeypatch.setattr(review,'project',identity)
    monkeypatch.setattr(review,'sample',lambda raw,grid,orientation,adjustment,x,y:raw[y,x])
    registration = {'orientation':(1,1),'adjustment_xy_scale':(0,0,1)}
    metrics = review.measure((None,registration,field,None),(adjacent,None,None,None),mask)
    assert metrics['signed_correlation'] > .99
    assert metrics['control_comparisons'] == 8
    assert metrics['specificity_margin'] > .8
