import numpy as np

from mdva.training.ar_roi_growth_model import connected_support
from mdva.training.ar_three_view_balance import apply
from mdva.training.ar_three_view_select import Component,as_mask,choice,conflicts


def test_growth_retains_seed_and_rejects_isolated_support():
    seed = np.zeros((12,12),dtype=bool)
    allowed = np.zeros_like(seed)
    seed[4:6,4:6] = True
    allowed[4,6:9] = True
    allowed[8:10,8:10] = True
    result = connected_support(seed,allowed)
    assert result.sum()==7 and np.all(result[seed])
    assert not result[8:10,8:10].any()


def test_selection_avoids_touching_masks_and_distinguishes_unconfirmed_alternatives():
    def square(view,identity,x,confidence,support):
        return Component(view,identity,(8,10,x,x+2),np.ones((2,2),bool),4,None,(),support,confidence)
    anchor = square(0,1,8,.75,0)
    neighbor = square(1,1,10,.80,1)
    independent = square(2,1,25,.99,0)
    assert conflicts(anchor,neighbor)
    assert ([c.view for c in choice([anchor,neighbor,independent],'concordant',.5,.1)]==[0])
    selected = choice([anchor,neighbor,independent],'all_ranked',.5,.1)
    assert [c.view for c in selected]==[2,0]
    assert as_mask(selected).sum()==8


def test_filtered_replacement_can_fall_back_to_original_without_duplicate():
    pixel = np.ones((2,2),bool)
    evidence = (0.,0.,0.,0.,.7,.9)
    anchor = Component(0,1,(8,10,8,10),pixel,4,None,evidence,0,.1)
    alternate = Component(1,1,(8,10,8,10),pixel,4,None,evidence,1,.2)
    keep, review = apply([anchor,alternate],[alternate],.3,.85)
    assert keep[0] is anchor and not review
    keep, review = apply([anchor,alternate],[alternate],.3,.95)
    assert not keep and review==[1]
