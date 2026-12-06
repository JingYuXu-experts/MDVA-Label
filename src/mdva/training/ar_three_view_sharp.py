"""Measure archived SHARP patch support for the fixed AR addition review set."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np

from .ar_fits_display_bridge import allocate
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_three_view_anchor import resolve
from .ar_three_view_evidence_policy import component_identity
from .ar_three_view_select import conflicts, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest, exclusive, now, output_path


def run(dataset,corpus,audit,physical,output):
    output = output_path(output,dataset)
    architecture,observations = read(corpus/'summary.json'),read(audit/'summary.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (architecture,observations))
            or architecture['rows_sha256']['development']!=digest(corpus/'development.json')
            or observations['cases_sha256']!=digest(audit/'cases.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('开发候选或独立观测列表指纹不同')
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    geometry = {r['uri']:r for r in read(corpus/'development.json')}
    pools,registered = allocate(physical)
    grouped = defaultdict(list)
    for row in read(audit/'cases.json'):
        if row['uri'] not in known:
            raise ValueError('只能核对旧开发图像')
        grouped[row['uri']].append(row)
    if sum(map(len,grouped.values()))!=37:
        raise ValueError('核对名单须保留全部已登记候选')
    protocol = {'code_sha256':digest(__file__),'sharp_code_sha256':digest(Path(__file__).with_name('ar_sharp_assist_audit.py')),
                'audit_sha256':digest(audit/'summary.json'),'corpus_sha256':digest(corpus/'summary.json'),
                'registered_sources':registered,'minimum_candidate_area_fraction':.5,
                'source':'definitive hmi.sharp_720s, observational cross-check; product publication as of image time is unverified',
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('观测复核协议有变化')
    atomic_json(plan,protocol)
    identity = digest(plan)

    def retrieve(uri):
        ready = pools['validation'].get(uri)
        if not ready:
            return None,None,[],{'reason':'no_registered_field'}
        stamp = datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        folder = output/'sources'/ready['source']['nominal_tai']
        try:
            records,receipt = intake(stamp,folder,True)
        except (OSError,ValueError,KeyError) as err:
            records,receipt = [],{'reason':str(err)}
        return stamp,folder,records,receipt

    cases = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i,(uri,retrieved) in enumerate(zip(grouped,pool.map(retrieve,grouped),strict=True),1):
            stamp,folder,patches,catalogue = retrieved
            evidence = grouped[uri]
            components = prepare(corpus/'development'/geometry[uri]['file'],geometry[uri])
            chosen,_ = resolve(components,True)
            anchors = [c for c in components if c.view==0]
            additions = {component_identity(c):c for c in chosen if not any(conflicts(c,a) for a in anchors)}
            ready = pools['validation'].get(uri)
            projected = []
            states = []
            if ready:
                current = ready['folder']/'aligned-los.npy'
                if digest(current)!=ready['array_sha256'] or any(r['registered_field_sha256']!=ready['array_sha256'] for r in evidence):
                    raise ValueError('同刻全日面磁图与候选证据不一致')
                receipt = ready['source']
                _,header,_,_ = checked_frame(ready['folder']/receipt['filename'],receipt,stamp)
                field = np.load(current,allow_pickle=False)
                for patch in patches:
                    try:
                        mask,details = evaluate_patch(patch,folder,field,header,ready['registration'],True)
                    except (OSError,ValueError,KeyError) as err:
                        states.append({'state':'invalid_patch','reason':str(err)})
                        continue
                    states.append(details)
                    if details['state']=='co_registered':
                        projected.append((mask,patch['metadata']['HARPNUM'],patch['metadata']['NOAA_ARS'],patch['metadata']['DATE']))
            for row in evidence:
                comp = additions[(row['view_index'],tuple(row['native_bbox']),row['area_pixels'])]
                y0,y1,x0,x1 = comp.box
                overlaps = []
                for mask,harp,noaa,processed in projected:
                    fraction = np.count_nonzero(mask[y0:y1,x0:x1]&comp.patch)/comp.area
                    if fraction:
                        overlaps.append({'harp':harp,'noaa_from_product':noaa,'candidate_fraction':fraction,
                                         'processed_time':processed})
                overlaps.sort(key=lambda record:-record['candidate_fraction'])
                if not projected:
                    state = 'no_verified_patch_on_image'
                elif overlaps and overlaps[0]['candidate_fraction']>=.5:
                    state = 'same_time_patch_covers_half'
                else:
                    state = 'no_half_area_support'
                cases.append({'case_id':row['case_id'],'uri':uri,'review_state':row['review_state'],
                              'state':state,'overlaps':overlaps,'patch_states':states,'catalogue':catalogue})
            atomic_json(output/'progress.json',{'state':'reviewing','images':i,'total':len(grouped),'updated_utc':now()})
    cases.sort(key=lambda r:r['case_id'])
    atomic_json(output/'cases.json',cases)
    result = {'state':'completed','groups':{name:dict(Counter(r['state'] for r in cases if r['review_state']==name))
                                           for name in sorted({r['review_state'] for r in cases})},
              'protocol_sha256':identity,'cases_sha256':digest(output/'cases.json'),'asof_availability_verified':False,
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','images':len(grouped),'total':len(grouped),'updated_utc':now()})
    return result


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','audit','physical','output'):
        p.add_argument('--'+name,required=True,type=Path)
    args = p.parse_args()
    with exclusive(output_path(args.output,args.dataset)/'study.lock'):
        print(run(**vars(args)),flush=True)
