"""Compare known AR regrouping outcomes with co-registered JSOC SHARP tracks."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_new_reference_sharp import announced_ids
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_training_coverage import validate_field
from .durable import atomic_json
from .journal import read
from .runtime import digest, exclusive, now, output_path


def relation(links):
    strong = [[x for x in entries if x['candidate_fraction']>=.50] for entries in links]
    if any(len(xs)!=1 for xs in strong):
        return 'one_or_both_unresolved'
    if len(strong)==1:
        return 'one_track'
    a,b = (xs[0] for xs in strong)
    return 'same_track' if a['harp']==b['harp'] else 'separate_tracks'


def run(dataset, candidate, hourly, physical, output):
    source, prep = read(hourly/'summary.json'),read(hourly/'protocol.json')
    verified, version = read(candidate/'summary.json'),read(candidate/'candidate.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (source,prep,verified,version))
            or source['protocol_sha256']!=digest(hourly/'protocol.json') or source['cases_sha256']!=digest(hourly/'cases.json')
            or verified['rows_sha256']!=digest(candidate/'masks.json') or version['data_sha256']!=manifest
            or prep['candidate_sha256']!=verified['version_sha256'] or verified['version_sha256']!=digest(candidate/'candidate.json')):
        raise ValueError('同刻磁图与冻结候选证据不一致')
    pools, physical_receipts = training_pool(physical,manifest)
    if prep['sources']!=physical_receipts:
        raise ValueError('配准档案身份变化')
    samples=read(hourly/'cases.json')
    plan={'code_sha256':digest(__file__),'base_sha256':digest(hourly/'summary.json'),
          'candidate_sha256':verified['version_sha256'],'manifest_sha256':manifest,'minimum_footprint_fraction':.50,
          'scope':'Definitive archive, retrospective. Shared HARP identifiers are evidence, not manual entity labels.',
          'test_accessed':False,'deployed':False}
    policy=output/'protocol.json'
    if policy.exists() and read(policy)!=plan:
        raise ValueError('冻结 SHARP 实验协议变化')
    atomic_json(policy,plan)
    register = {r['uri']:r for r in read(candidate/'masks.json')}
    validation = pools['validation']
    if not all(row['uri'] in validation for row in samples):
        raise ValueError('只接受已核验的开发磁场对应')

    def acquire(case):
        stamp = datetime.strptime(FILENAME.fullmatch(Path(case['uri']).name)[1],'%Y%m%d_%H%M%S')
        folder = output/'sources'/stamp.strftime('%Y%m%d_%H%M%S')
        try:
            records, receipt = intake(stamp,folder,True)
        except (OSError,ValueError,KeyError) as exc:
            records, receipt = [],{'error':str(exc)}
        return stamp,folder,records,receipt

    rows=[]
    with ThreadPoolExecutor(max_workers=4) as workers:
        for i,(case,(stamp,folder,patches,source_receipt)) in enumerate(zip(samples,workers.map(acquire,samples),strict=True),1):
            uri=case['uri']
            base=validation[uri]
            record=base['source']
            if record['sha256']!=case['current_source_sha256']:
                raise ValueError('同一观测的原磁图改变')
            _,header,_,observed=checked_frame(base['folder']/record['filename'],record,stamp)
            if observed.isoformat()!=case['utc']:
                raise ValueError('地面档案观测时刻不符')
            grid=validate_field(base)
            address=register[uri]
            path=candidate/address['asset']
            if digest(path)!=address['mask_sha256']:
                raise ValueError('候选掩膜变化')
            with Image.open(path) as image:
                raster=np.asarray(image)
            links=[[] for _ in case['components']]
            status=Counter()
            for patch in patches:
                try:
                    mask,info=evaluate_patch(patch,folder,grid,header,base['registration'],True)
                except (OSError,KeyError,ValueError) as exc:
                    status['invalid_patch']+=1
                    continue
                status[info['state']]+=1
                if info['state']!='co_registered':
                    continue
                m=patch['metadata']
                for values,component in zip(links,case['components'],strict=True):
                    cells=raster==component['component']
                    fraction=float((cells & mask).sum()/cells.sum())
                    if fraction>0:
                        values.append({'harp':m['HARPNUM'],'noaa_ids':sorted(announced_ids(m['NOAA_ARS'])),
                                       'candidate_fraction':fraction,'magnetic_agreement':info['same_observation_correlation']})
            rows.append({'uri':uri,'kind':case['kind'],'utc':case['utc'],'state':relation(links) if status['co_registered'] else 'no_aligned_patch',
                         'links':links,'patch_states':dict(status),'catalog':source_receipt})
            atomic_json(output/'progress.json',{'state':'checking','processed':i,'total':len(samples)})
    atomic_json(output/'rows.json',rows)
    result={'state':'completed','records':len(rows),'groups':{group:dict(Counter(r['state'] for r in rows if r['kind']==group))
            for group in ('review','gained','lost')},'protocol_sha256':digest(policy),'rows_sha256':digest(output/'rows.json'),
            'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed'})
    return result


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','hourly','physical','output'):
        cli.add_argument('--'+name,type=Path,required=True)
    args=cli.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(run(**vars(args)),flush=True)
