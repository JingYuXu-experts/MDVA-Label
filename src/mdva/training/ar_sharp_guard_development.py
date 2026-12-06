"""Replay the SHARP-supported join policy fixed on the original training hold."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_candidate_field_evidence import training_pool
from .ar_fragment_residuals import overlap_table
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_island_identity import evaluate_groups
from .ar_protected_merge import gate, matched_ids
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_sharp_split_identity import relation
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest, exclusive, now, output_path


def run(dataset, candidate, consensus, physical, sharp, hourly, held, output):
    confirmation, rule = read(held/'summary.json'),read(held/'protocol.json')
    prior, verified = read(sharp/'summary.json'),read(hourly/'summary.json')
    result, reference = read(consensus/'summary.json'),read(candidate/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (confirmation,rule,prior,verified,result,reference)) or not confirmation['passed']
            or confirmation['protocol_sha256']!=digest(held/'protocol.json') or confirmation['rows_sha256']!=digest(held/'rows.json')
            or rule['data_sha256']!=manifest or rule['candidate_sha256']!=reference['version_sha256']
            or reference['version_sha256']!=digest(candidate/'candidate.json') or reference['rows_sha256']!=digest(candidate/'masks.json')
            or rule['sharp_pilot_sha256']!=digest(sharp/'summary.json') or prior['rows_sha256']!=digest(sharp/'rows.json')
            or read(sharp/'protocol.json')['base_sha256']!=digest(hourly/'summary.json')
            or verified['cases_sha256']!=digest(hourly/'cases.json')
            or result['rows_sha256']['development']!=digest(consensus/'development.json')
            or rule['original_hold_sha256']!=result['rows_sha256']['hold']):
        raise ValueError('规则未通过训练留出或冻结身份变化')
    pools, sources = training_pool(physical,manifest)
    if sources!=rule['physical_sources']:
        raise ValueError('实测档案指纹变化')
    plan={'code_sha256':digest(__file__),'hold_sha256':digest(held/'summary.json'),
          'consensus_sha256':digest(consensus/'summary.json'),'candidate_sha256':reference['version_sha256'],
          'rule':rule['rule'],'scope':'Full earlier development split. Retrospective SHARP archive, pilot previously examined; independent test unopened.',
          'test_accessed':False,'deployed':False}
    token=output/'protocol.json'
    if token.is_file() and read(token)!=plan:
        raise ValueError('开发复算规则变化')
    atomic_json(token,plan)
    identity=digest(token)
    data=SegmentationDataset(dataset,'AR','validation')
    index={r['uri']:r for r in data.rows}
    masks={r['uri']:r for r in read(candidate/'masks.json')}
    cases=read(consensus/'development.json')
    if len(cases)!=276 or {r['uri'] for r in cases}!=set(index):
        raise ValueError('固定开发名单变化')
    known = {(r['uri'],r['kind']):r for r in read(hourly/'cases.json')}
    cached = {(r['uri'],tuple(x['component'] for x in known[(r['uri'],r['kind'])]['components'])):r
              for r in read(sharp/'rows.json') if r['kind'] in ('gained','lost')}

    def retrieve(r):
        uri=r['uri']
        stamp=datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        folder=output/'sources'/stamp.strftime('%Y%m%d_%H%M%S')
        try:
            patches, receipt=intake(stamp,folder,True)
        except (OSError,ValueError,KeyError) as exc:
            patches,receipt=[],{'error':str(exc)}
        return uri,(stamp,folder,patches,receipt)

    subjects = [r for r in cases if r['uri'] in pools['validation'] and any(
        (r['uri'],tuple(p['ids'])) not in cached for p in r['geometry_pairs'])]
    with ThreadPoolExecutor(max_workers=4) as executor:
        observations=dict(executor.map(retrieve,subjects))
    rows=[]
    for n,r in enumerate(cases,1):
        if (output/'PAUSE').exists():
            raise InterruptedError('已在图像边界暂停，可复用下载缓存')
        uri=r['uri']
        baseline=r['baseline']
        result=baseline
        accepted=[]
        options=[]
        if r['geometry_pairs']:
            known_mask=masks[uri]
            source_path=candidate/known_mask['asset']
            if digest(source_path)!=known_mask['mask_sha256']:
                raise ValueError('原冻结掩膜变化')
            with Image.open(source_path) as photo:
                native=np.asarray(photo)
            fields=[]
            if uri in observations:
                stamp,folder,patches,receipt=observations[uri]
                base=pools['validation'][uri]
                src=base['source']
                _,header,_,_=checked_frame(base['folder']/src['filename'],src,stamp)
                grid=validate_field(base)
                for patch in patches:
                    try:
                        mask,checks=evaluate_patch(patch,folder,grid,header,base['registration'],True)
                    except (OSError,ValueError,KeyError):
                        continue
                    if checks['state']=='co_registered':
                        fields.append((patch['metadata']['HARPNUM'],mask))
            for pair in r['geometry_pairs']:
                ids=pair['ids']
                archived=cached.get((uri,tuple(ids)))
                if archived:
                    links=archived['links']
                else:
                    links=[]
                    for key in ids:
                        cells=native==key
                        links.append([{'harp':k,'candidate_fraction':float((cells&area).sum()/cells.sum())}
                                      for k,area in fields if np.any(cells&area)])
                state=relation(links)
                if state=='same_track':
                    accepted.append(ids)
                options.append({'ids':ids,'state':state,'links':links,'archived_pilot':bool(archived)})
            if accepted:
                ref=np.load(data.source(index[uri]['mask_uri']),allow_pickle=False)
                table=overlap_table(native,ref,baseline)
                if evaluate_groups(table,[])!=baseline:
                    raise ValueError('已登记模型的逐图基准不同')
                result=evaluate_groups(table,accepted)
        before,after=matched_ids(baseline),matched_ids(result)
        rows.append({'uri':uri,'baseline':baseline,'score':result,'gained':sorted(after-before),
                     'lost':sorted(before-after),'accepted':accepted,'options':options})
        if n%16==0 or n==len(cases):
            atomic_json(output/'progress.json',{'state':'checking','processed':n,'total':len(cases)})
    baseline=totals([r['baseline'] for r in rows])
    total=totals([r['score'] for r in rows])
    losses=sum(len(r['lost']) for r in rows)
    atomic_json(output/'rows.json',rows)
    summary={'state':'completed','images':len(rows),'baseline':baseline,'result':total,
              'gained':sum(len(r['gained']) for r in rows),'lost':losses,
              'joins':sum(len(r['accepted']) for r in rows),'proposed':sum(len(r['options']) for r in rows),
              'reasons':dict(Counter(x['state'] for r in rows for x in r['options'])),
              'passed':not losses and gate(baseline,total),'protocol_sha256':identity,'rows_sha256':digest(output/'rows.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed'})
    return summary


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','consensus','physical','sharp','hourly','held','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc)})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
