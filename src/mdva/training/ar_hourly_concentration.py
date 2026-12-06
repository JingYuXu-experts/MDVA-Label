"""Describe magnetic concentration against equal-shape, equal-radius locations."""
from pathlib import Path
import math
import numpy as np
from PIL import Image
from .ar_extra_hourly import OUT,PILOT
from .ar_training_coverage import validate_field
from .ar_candidate_field_evidence import training_pool
from .ar_physical_growth import C,D,index
from .journal import read
from .durable import atomic_json
from .runtime import digest

def contrast(native,mask,field,center):
    y,x=np.where(mask);cx,cy=center; dx=x.mean()-cx;dy=y.mean()-cy
    controls=[];occupied=np.zeros_like(mask)
    for angle in (15,-15,30,-30,45,-45,60,-60,90,-90,135,-135,180):
        a=math.radians(angle)
        xx=x+round(dx*math.cos(a)-dy*math.sin(a)-dx)
        yy=y+round(dx*math.sin(a)+dy*math.cos(a)-dy)
        if min(xx.min(),yy.min())<0 or xx.max()>=field.shape[1] or yy.max()>=field.shape[0]:continue
        if native[yy,xx].any() or occupied[yy,xx].any():continue
        values=field[yy,xx]
        if np.isfinite(values).mean()<.95:continue
        controls.append(float(np.nanpercentile(abs(values),95)))
        occupied[yy,xx]=True
    values=field[mask]
    measured=float(np.nanpercentile(abs(values),95)) if np.isfinite(values).mean()>=.95 else None
    median=float(np.median(controls)) if len(controls)>=6 else None
    return {'candidate_p95_gauss':measured,'control_count':len(controls),'control_p95_gauss':controls,
            'ratio':measured/median if measured is not None and median and median>0 else None}
def run():
    records=read(PILOT/'before.json')['cases']
    pool,_=training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    known=index(read(C/'masks.json'));results=[]
    for u in sorted({v['uri'] for v in records if v['uri'] in pool['validation']}):
        base=pool['validation'][u];field=validate_field(base);m=known[u];p=C/m['asset']
        if digest(p)!=m['mask_sha256']:raise ValueError('候选文件摘要不符')
        native=np.array(Image.open(p));dx,dy,_=base['registration']['adjustment_xy_scale']
        for row in (r for r in records if r['uri']==u):
            mask=np.isin(native,row['native_ids'])
            results.append({'uri':u,'footprint_sha256':row['footprint_sha256'],**contrast(native,mask,field,(511.5+dx,511.5+dy))})
    atomic_json(OUT/'concentration.json',{'code_sha256':digest(__file__),'baseline_sha256':digest(PILOT/'before.json'),'cases':results})
    print(len(results))
if __name__=='__main__':run()

