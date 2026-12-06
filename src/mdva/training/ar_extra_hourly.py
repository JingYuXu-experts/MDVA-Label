"""Supplement archived AR evidence with two measured, co-rotated HMI frames."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import random

import numpy as np
from PIL import Image

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME, snapshot
from .ar_hourly_review import measure
from .ar_physical_growth import C, D, O, index
from .ar_training_coverage import validate_field
from .durable import atomic_json
from .journal import read
from .runtime import digest, exclusive

PILOT = O.parent/'ar-extra-hourly-20261204-v2'
OUT = O.parent/'ar-extra-hourly-full-20261204'
def run():
    previous = read(PILOT/'before.json')
    baseline = OUT/'before.json'
    if not baseline.exists():
        if previous['counts'].get('证据不足') != 137:
            raise ValueError('缺少本轮冻结的初始自动评价')
        atomic_json(baseline, previous)
    cases = read(baseline)['cases']
    masks = index(read(C/'masks.json'))
    pools,_ = training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    grouped = defaultdict(list)
    for r in cases:
        if r['uri'] in pools['validation']:
            grouped[r['uri']].append(r)
    pending = sorted(u for u,rs in grouped.items() if any(r['status']=='证据不足' and r['area']>=64 for r in rs))
    rng=random.Random(2026)
    dates=list(pending)
    controls=sorted(u for u,rs in grouped.items() if u not in dates and any(r['status']!='证据不足' for r in rs))
    dates += [u for u in controls if any(r['area']>=64 for r in grouped[u])]
    plan={'baseline':digest(baseline),'code':digest(__file__),'dates':dates,'eligible_dates':len(pending),'seed':2026}
    if (OUT/'plan.json').exists() and read(OUT/'plan.json')!=plan:raise ValueError('资料或规则已变化')
    atomic_json(OUT/'plan.json',plan)
    def process(uri):
        stamp=datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        key=stamp.strftime('%Y%m%d_%H%M%S')
        record=OUT/'rows'/(key+'.json')
        if record.exists():return read(record)
        base=pools['validation'][uri]
        _,header,_,observed=checked_frame(base['folder']/base['source']['filename'],base['source'],stamp)
        ctx=header,base['registration'],validate_field(base),observed
        entry=masks[uri];asset=C/entry['asset']
        if digest(asset)!=entry['mask_sha256']:raise ValueError('候选掩膜变化')
        native=np.array(Image.open(asset))
        rows=[dict(uri=uri,footprint_sha256=r['footprint_sha256'],candidate=r['candidate'],area=r['area'],before=r['status'],hours={}) for r in grouped[uri]]
        proofs={}
        for h in (-1,1):
            when=stamp+timedelta(hours=h);nominal=when.strftime('%Y%m%d_%H%M%S')
            try:
                path,receipt=snapshot({'uri':f'hmi.m_720s.{nominal}_TAI.3.magnetogram.jpg'},OUT/'sources'/nominal, cached=PILOT/'sources'/nominal)
                frame=checked_frame(path,receipt,when)
                proofs[str(h)]={'source':receipt,'observed_utc':frame[3].isoformat()}
            except (OSError,ValueError,KeyError) as exc:
                proofs[str(h)]={'error':str(exc)};frame=None
            for frozen,row in zip(grouped[uri],rows,strict=True):
                mask=np.isin(native,frozen['native_ids'])
                if hashlib.sha256(np.packbits(mask).tobytes()).hexdigest()!=row['footprint_sha256']:raise ValueError('轮廓变化')
                row['hours'][str(h)]=measure(ctx,frame,mask) if frame else {'state':'unavailable'}
            del frame
        value=dict(uri=uri,sources=proofs,rows=rows);atomic_json(record,value);return value
    all_rows=[]
    with ThreadPoolExecutor(max_workers=1) as threads:
        for i,day in enumerate(threads.map(process,dates),1):
            all_rows.extend(day['rows'])
            atomic_json(OUT/'progress.json',{'dates':i,'total':len(dates)})
    atomic_json(OUT/'summary.json',{'state':'completed','plan_sha256':digest(OUT/'plan.json'),'rows':all_rows})
    print('dates',len(dates),'candidates',len(all_rows),flush=True)
if __name__=='__main__':
    OUT.mkdir(parents=True,exist_ok=True)
    with exclusive(OUT/'study.lock'):run()

