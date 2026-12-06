from math import log1p

from mdva.training.ar_sharp_neighbor_joins import isolated_pairs, nearby_pairs


def test_original_geometry_proposals_reserve_all_endpoints():
    edge = lambda a,b,gap:{'ids':[a,b],'features':[log1p(gap)]}
    options = [edge(1,3,10), edge(2,4,12), edge(5,6,32), edge(7,8,33)]
    assert nearby_pairs(options,[{'ids':[1,2]}]) == [[5,6]]


def test_track_proposals_exclude_shared_or_competing_identities():
    valid = {'harp':'111','candidate_fraction':.66,'noaa_ids':[12001]}
    shared = {'harp':'222','candidate_fraction':.85,'noaa_ids':[12002,12003]}
    exact = {'harp':'333','candidate_fraction':.50,'noaa_ids':[12004]}
    options = [[1,2],[1,3],[4,5],[6,7]]
    links = {1:[valid],2:[valid],3:[valid],4:[shared],5:[shared],6:[exact],7:[exact]}
    isolated, supported = isolated_pairs(options,links)
    assert supported == [[1,2],[1,3],[6,7]]
    assert isolated == [[6,7]]
