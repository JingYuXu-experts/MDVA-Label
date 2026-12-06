from datetime import date

import numpy as np

from mdva.training.ar_fresh_weak_campaign import select
from mdva.training.ar_fresh_compact_cores import compact_core,pair_core
from mdva.training.ar_unlabelled_core_probe import probe_mask


def row(number,longitude,section):
    return {'short_noaa':number,'longitude_west_deg':longitude,'section':section}


def test_select_uses_small_reported_spots_or_plages_and_unique_noaa():
    one,two,three=[date(2026,3,n) for n in (1,2,3)]
    region=row(4381,58,'IA')
    reports={
        one:{'state':'available','sha256':'1','raw':b'',
             'report':{'visible_regions':[region,row(4382,58,'IA'),row(4382,59,'IA')]}},
        two:{'state':'available','sha256':'2','raw':b'4383 N15W58 244 0010 Axx 01 01 Alpha\n4384 N15W58 244 0120 Axx 01 01 Beta\n',
             'report':{'visible_regions':[region,row(4383,58,'I'),row(4384,58,'I')]}},
        three:{'state':'available','sha256':'3','raw':b'',
               'report':{'visible_regions':[row(4385,58,'IA')]}},
    }
    selected,total=select(reports,{4384},{three},4)
    assert total==2
    assert [(row['short_noaa'],row['day']) for row in selected]==[(4381,str(one)),(4383,str(two))]


def test_compact_core_requires_bounded_measured_field_and_opposite_signs_do_not_pair():
    yy,xx=np.ogrid[:1024,:1024]
    field=(123*np.exp(-((xx-540)**2+(yy-525)**2)/70.)).astype(np.float32)
    where=(540.,525.)
    assert compact_core(np.zeros_like(field),where) is None
    unit=compact_core(field,where)
    other=compact_core(-field,where)
    assert unit['area']<256 and unit['field_p95']<=200.
    header={'RSUN_OBS':960,'CRLT_OBS':0,'CRLN_OBS':130}
    consistent=pair_core((header,field),(header,field),unit,unit,0)
    reversed_sign=pair_core((header,field),(header,-field),unit,other,0)
    assert consistent['passes_screen'] and consistent['projected_iou']>.98
    assert not reversed_sign['passes_screen']


def test_core_overlap_reports_single_candidate_separately():
    core={'offset':[0,0],'cut':np.ones((2,2),dtype=bool)}
    result=probe_mask(np.array([[1,1],[2,2]],dtype=np.uint16),core)
    assert result['coverage']==1 and result['single_candidate_coverage']==.5
