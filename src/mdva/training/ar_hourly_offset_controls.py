"""Negative-location controls for simultaneous repeated HMI measurements."""
from collections import defaultdict
from datetime import datetime,timedelta
from pathlib import Path
import math
import numpy as np
from PIL import Image
from .ar_extra_hourly import PILOT,OUT
from .ar_hourly_review import checked_frame,measure,plot
from .ar_training_coverage import validate_field
from .ar_candidate_field_evidence import training_pool
from .ar_physical_growth import C,D,index,picture
from .ar_hmi_registration import FILENAME
from .journal import read
from .durable import atomic_json
from .runtime import digest

def passes(hours):
    return all((hours.get(str(h),{}).get('signed_correlation') or 0)>=.6
               and hours[str(h)].get('control_comparisons',0)>=6
               and (hours[str(h)].get('specificity_margin') or 0)>=.2 for h in (-1,1))

def run():
    from .datasets import SegmentationDataset
    data=SegmentationDataset(D,'AR','validation')
    pool,_=training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    known=index(read(C/'masks.json'))
    old={(r['uri'],r['candidate']):r for r in read(PILOT/'before.json')['cases']}
    rows=[];examples={}
    for file in sorted((PILOT/'rows').glob('*.json')):
        day=read(file);u=day['uri'];base=pool['validation'][u]
        stamp=datetime.strptime(FILENAME.fullmatch(Path(u).name)[1],'%Y%m%d_%H%M%S')
        _,head,_,observed=checked_frame(base['folder']/base['source']['filename'],base['source'],stamp)
        ctx=head,base['registration'],validate_field(base),observed
        frames={}
        for h in (-1,1):
            when=stamp+timedelta(hours=h);folder=PILOT/'sources'/when.strftime('%Y%m%d_%H%M%S')
            meta=day['sources'][str(h)].get('source')
            if meta:frames[h]=checked_frame(folder/meta['filename'],meta,when)
        native=np.array(Image.open(C/known[u]['asset']))
        for row in day['rows']:
            mask=np.isin(native,old[u,row['candidate']]['native_ids'])
            yy,xx=np.nonzero(mask);x=xx.mean()-511.5;y=yy.mean()-511.5
            controls=[]
            for degrees in (-18,18):
                a=math.radians(degrees)
                dx=round(x*math.cos(a)-y*math.sin(a)-x)
                dy=round(x*math.sin(a)+y*math.cos(a)-y)
                sx=xx+dx;sy=yy+dy
                if min(sx.min(),sy.min())<0 or max(sx.max(),sy.max())>=1024 or native[sy,sx].any():continue
                shifted=np.zeros_like(mask);shifted[sy,sx]=True
                hours={str(h):measure(ctx,f,shifted) for h,f in frames.items()}
                if all(hours.get(str(h),{}).get('state')=='measured' for h in (-1,1)):
                    controls.append({'shift_xy':[dx,dy],'passes':passes(hours),'hours':hours})
            hit=passes(row['hours'])
            measured=all(row['hours'].get(str(h),{}).get('state')=='measured' for h in (-1,1))
            rows.append({'uri':u,'candidate':row['candidate'],'measured':measured,'passes':hit,'controls':controls})
            tag='both' if hit and any(c['passes'] for c in controls) else 'specific' if hit else 'insufficient'
            if tag not in examples and len(frames)==2 and controls and measured:
                path=OUT/(tag+'.png')
                plot(Image.open(data.source(u)).convert('L'),ctx,frames,[mask],path)
                examples[tag]={'uri':u,'candidate':row['candidate'],'image':picture(Image.open(path))}
    atomic_json(OUT/'controls.json',{'cases':rows,'examples':examples,'angle_degrees':18})
    print(len(rows),flush=True)
if __name__=='__main__':run()

