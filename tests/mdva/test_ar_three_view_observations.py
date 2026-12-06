from mdva.training.ar_three_view_evidence_policy import support_scores
from mdva.training.ar_three_view_observations import temporal_stats


def sample(at):
    return {'observed_utc':at,'candidate_box':{'signed_correlation':.8}}


def test_prospective_evidence_rejects_future_time_and_bulletin():
    base = {'source_time_utc':'2021-03-01T12:00:00+00:00',
            'neighbors':{'-12':sample('2021-03-01T00:00:00+00:00'),
                         '12':sample('2021-03-02T00:00:00+00:00')},
            'srs':{'prior':{'issued_utc':'2021-03-01T01:00:00+00:00','nearby_positions':[{'short_number':4}]}}}
    assert all(support_scores(base,12).values())
    base['srs']['prior']['issued_utc'] = '2021-03-02T00:00:00+00:00'
    assert support_scores(base,12)=={'earlier_magnetic':True,'earlier_magnetic_and_prior_srs':False}
    base['neighbors']['-12']['observed_utc'] = '2021-03-02T00:00:00+00:00'
    assert not any(support_scores(base,12).values())


def test_unavailable_neighbor_remains_unmeasured_in_summary():
    one = {'continuum':{'state':'missing_or_ambiguous'},'neighbors':{
        '-12':sample('2021-03-01T00:00:00+00:00'),'12':{'state':'insufficient_geometry'}}}
    result = temporal_stats([one],12)
    assert result['cases']==1 and result['bilateral_measured']==0
    assert result['-12']['measured']==1 and result['12']['measured']==0
