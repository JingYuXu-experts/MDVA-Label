"""Associate earlier SRS positions with the exact, frozen AR footprints."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_candidate_review_srs import acquire
from .ar_extra_hourly import OUT, PILOT
from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_island_identity import identity_map
from .ar_physical_growth import R,C,N,D,index
from .ar_srs_geometry_audit import load_coordinates, unique_links
from .forecast_srs_availability import lookup_day, utc
from .journal import read
from .durable import atomic_json
from .runtime import digest

def run():
    rows=read(PILOT/'before.json')['cases']
    pools,_=training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    pool=pools['validation']
    uris=sorted({r['uri'] for r in rows if r['uri'] in pool})
    dates={u:lookup_day(utc(pool[u]['time_utc'])) for u in uris}
    def fetch(day):
        return day,acquire(day,OUT/'srs',R/'ar-candidate-review-srs-01/srs')
    with ThreadPoolExecutor(max_workers=4) as ex:
        reports=dict(ex.map(fetch,sorted(set(dates.values()))))
    known=index(read(C/'masks.json')); guards=index(read(R/'ar-sharp-guard-development-01/rows.json'));extra=index(read(N/'development.json'))
    entries=[]
    for uri in uris:
        day=dates[uri];raw,report,sha=reports[day]
        record={'uri':uri,'sha256':sha,'issued':report.get('issued_utc'),'links':{},'state':'unavailable'}
        if raw is not None:
            base=pool[uri];stamp=datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
            _,header,_,obs=checked_frame(base['folder']/base['source']['filename'],base['source'],stamp)
            if report['corrected_marker'] or utc(report['issued_utc'])>obs:
                record['state']='release_not_verified'
            else:
                xy=load_coordinates(raw,report,obs,header,base['registration'])
                m=known[uri];p=C/m['asset']
                if digest(p)!=m['mask_sha256']:raise ValueError('候选身份变化')
                native=np.array(Image.open(p))
                labels=identity_map(int(native.max()),guards[uri]['accepted']+extra[uri]['added'])[native]
                links,ambiguous=unique_links(xy,labels)
                for candidate,number in links.items():
                    x,y=xy[number];yy,xx=np.where(labels==candidate)
                    record['links'][str(candidate)]=dict(number=number,pixel_distance=float(np.min(np.hypot(xx-x,yy-y))))
                record.update(state='measured',ambiguous=ambiguous)
        entries.append(record)
    atomic_json(OUT/'prior-srs.json',{'cases':entries,'baseline_sha256':digest(PILOT/'before.json')})
    print(len(entries),flush=True)
if __name__=='__main__':run()

