import numpy as np

from mdva.training.ar_objective_filter import Scene, apply, metrics, positive_labels
from mdva.training.ar_objective_seed_gate import choices
from mdva.training.ar_three_view_global import graph
from mdva.training.ar_three_view_select import Component, as_mask
from mdva.training.recognition_approximate_audit import pair_regions


def square(view, label, x0, x1):
    patch = np.ones((10,x1-x0),dtype=bool)
    return Component(view,label,(10,20,x0,x1),patch,patch.size,None,())


def scene(entries, references, sizes, ids):
    return Scene(entries,np.zeros((len(entries),1)),graph(entries),np.array(references),
                 np.array(sizes),np.array(ids),None,None,'synthetic','2020-01-01')


def test_fast_match_coincides_with_native_metric_at_coverage_limits():
    p = square(0,1,10,20)
    q = square(3,2,40,50)
    reference = np.zeros((1024,1024),dtype=np.int32)
    reference[10:20,12:22] = 51
    reference[10:20,42:50] = 901
    s = scene([p,q],[[80,0],[0,80]],[100,80],[51,901])
    assert metrics(s,[0,1],detail=True)==pair_regions(as_mask([p,q]),reference,'AR')
    assert list(positive_labels(s))==[True,True]
    assert metrics(s,[],detail=True)==pair_regions(as_mask([]),reference,'AR')


def test_protection_never_replaces_multiple_anchors_with_a_bridge():
    p = square(0,1,10,20)
    q = square(0,2,25,35)
    broad = square(3,1,10,35)
    s = scene([p,q,broad],[[],[],[]],[],[])
    selection,pending = apply(s,np.array([.2,.3,.99]),'protected',.50,0.)
    assert selection==[0,1]
    assert pending==[]


def test_review_preserves_only_unique_non_displayed_locations():
    candidates = [square(0,1,10,20),square(3,2,40,50),square(3,3,41,51),square(3,4,60,70)]
    s = scene(candidates,[[],[],[],[]],[],[])
    selected, review = apply(s,np.array([.80,.48,.47,.20]),'joint',.50,0.)
    assert selected==[0]
    assert review==[1]


def test_pixel_gate_discards_weak_component_without_trimming_strong_component_outline():
    field = np.zeros((48,48),dtype=np.float32)
    field[10:14,10:14] = .55
    field[26:34,28:36] = .55
    field[28:32,30:34] = .88
    count, variants = choices(field,np.ones((3,3),np.uint8),(.75,))
    assert count==2
    retained, rebuilt = variants[.75]
    assert not retained[10:14,10:14].any()
    assert retained[26:34,28:36].all()
    assert 0<rebuilt.sum()<retained.sum()
