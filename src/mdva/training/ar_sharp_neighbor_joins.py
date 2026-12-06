"""Test additional, uniquely supported nearby AR pairs without changing the frozen guard."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from math import log1p
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch

from .ar_candidate_field_evidence import training_pool
from .ar_fragment_candidate import native_candidates
from .ar_fragment_residuals import overlap_table
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME, review, snapshot
from .ar_island_identity import evaluate_groups, pair_features
from .ar_new_reference_sharp import announced_ids
from .ar_protected_merge import gate, matched_ids
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_sharp_split_identity import relation
from .ar_training_coverage import validate_field
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


MAX_GAP = 32


def nearby_pairs(edges, geometry_pairs):
    reserved = {i for pair in geometry_pairs for i in pair['ids']}
    return [e['ids'] for e in edges if e['features'][0]<=log1p(MAX_GAP) and reserved.isdisjoint(e['ids'])]


def isolated_pairs(options, links):
    supported = []
    for pair in options:
        a,b = (links[candidate] for candidate in pair)
        if relation([a,b])=='same_track' and len(next(x for x in a if x['candidate_fraction']>=.50)['noaa_ids'])==1:
            supported.append(pair)
    degree = Counter(identity for pair in supported for identity in pair)
    return [pair for pair in supported if all(degree[identity]==1 for identity in pair)],supported


def registration_for(row, data, folder, registered):
    if row['uri'] in registered:
        return registered[row['uri']]
    location=folder/'base'
    saved=read(location/'receipt.json')
    if saved is None:
        saved=review(data,row,'train',location,None)
        atomic_json(location/'receipt.json',saved)
    return {**saved,'folder':location}


def collect(rows):
    guarded, new = (totals([r[key] for r in rows]) for key in ('guarded','score'))
    original = totals([r['original'] for r in rows])
    lost = sum(len(r['lost']) for r in rows)
    lost_original=sum(len(matched_ids(r['original'])-matched_ids(r['score'])) for r in rows)
    delta={'gained':sum(len(r['gained']) for r in rows),'lost':lost,'lost_vs_original':lost_original,
           'joins':sum(len(r['added']) for r in rows),'proposed':sum(len(r['options']) for r in rows),
           'images_evaluated':sum(bool(r['options']) for r in rows)}
    held = not lost and not lost_original and bool(delta['joins']) and new['unmatched']<guarded['unmatched']
    return {'images':len(rows),'baseline':original,'guarded':guarded,'result':new,**delta,
            'eligible_for_development':held and gate(original,new),
            'passes_vs_original':not lost_original and gate(original,new),
            'passes_vs_guarded':not lost and gate(guarded,new)}


def run(dataset, candidate, consensus, geometry, physical, held, development, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    version, receipt = read(candidate/'candidate.json'),read(candidate/'summary.json')
    driver, identity = read(consensus/'summary.json'),read(consensus/'protocol.json')
    old_hold, old_dev = read(held/'summary.json'),read(development/'summary.json')
    source_geom=read(geometry/'summary.json')
    manifest=digest(dataset/'manifest-hashes.json')
    if (any(x['test_accessed'] for x in (version,receipt,driver,identity,old_hold,old_dev,source_geom))
            or receipt['version_sha256']!=digest(candidate/'candidate.json') or version['data_sha256']!=manifest
            or receipt['rows_sha256']!=digest(candidate/'masks.json') or identity['candidate_sha256']!=receipt['version_sha256']
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or driver['protocol_sha256']!=digest(consensus/'protocol.json')
            or any(driver['rows_sha256'][n]!=digest(consensus/f'{n}.json') for n in ('hold','development'))
            or old_hold['rows_sha256']!=digest(held/'rows.json') or old_dev['rows_sha256']!=digest(development/'rows.json')
            or read(development/'protocol.json')['hold_sha256']!=digest(held/'summary.json')
            or source_geom['protocol_sha256']!=digest(geometry/'protocol.json')
            or read(geometry/'protocol.json')['source_sha256']!=receipt['version_sha256']):
        raise ValueError('归组延伸需要完全一致的冻结对照')
    pools, upstream = training_pool(physical,manifest)
    if upstream!=read(held/'protocol.json')['physical_sources']:
        raise ValueError('实测配准文件来源变化')
    plan={'code_sha256':digest(__file__),'data_sha256':manifest,'candidate_sha256':receipt['version_sha256'],
          'geometry_sha256':digest(geometry/'summary.json'),'consensus_sha256':digest(consensus/'summary.json'),
          'older_hold_sha256':digest(held/'summary.json'),'older_dev_sha256':digest(development/'summary.json'),
          'physical':upstream,'max_gap':MAX_GAP,'minimum_coverage':.50,
          'rule':'Add only degree-one close pairs both uniquely supported by the same single-NOAA SHARP track. Every previous proposal reserves its endpoints, accepted or rejected.',
          'test_accessed':False,'deployed':False}
    protocol=output/'protocol.json'
    if protocol.exists() and read(protocol)!=plan:
        raise ValueError('原方案已冻结')
    atomic_json(protocol,plan)
    stamp_hash=digest(protocol)
    samples={r['uri']:r for r in read(candidate/'masks.json')}
    model,card = load_model(package,device='cpu')
    aux,_ = load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('原模型身份变化')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))

    def replay(part):
        split='train' if part=='hold' else 'validation'
        data=SegmentationDataset(dataset,'AR',split)
        registry={r['uri']:r for r in data.rows}
        native_cases=read(consensus/f'{part}.json')
        expected={r['uri']:r for r in read(development/'rows.json')} if part=='development' else {}
        kept={r['uri'] for r in read(held/'rows.json') if r['accepted']}
        hold_geometry={}
        if part=='hold':
            hold_geometry={r['uri']:r for f in (geometry/'hold').glob('*.json') if (r:=read(f))}
        if (len(native_cases)!=(96 if part=='hold' else 276) or not all(r['uri'] in registry for r in native_cases)
                or (part=='hold' and (set(hold_geometry)!={r['uri'] for r in native_cases} or
                    any(r['protocol_sha256']!=source_geom['protocol_sha256'] for r in hold_geometry.values())))):
            raise ValueError('抽样与候选范围不一致')

        def native_mask(uri):
            if part=='hold':
                with Image.open(data.source(uri)) as im:
                    return native_candidates(im,model,aux,version['display_lut'],card['config']['size'],'cuda')[0]
            m=samples[uri]
            path=candidate/m['asset']
            if digest(path)!=m['mask_sha256']:
                raise ValueError('原冻结掩膜变化')
            with Image.open(path) as im:
                return np.asarray(im)

        options={}
        for r in native_cases:
            uri=r['uri']
            if part=='hold':
                item=hold_geometry[uri]
                if item['table']['baseline']!=r['baseline']:
                    raise ValueError('原留出候选身份变化')
                edges = item['edges']
            else:
                if r['baseline']['candidates']<2 or uri not in pools[split]:
                    continue
                with Image.open(data.source(uri)) as picture:
                    edges=pair_features(native_mask(uri),np.asarray(picture.convert('L')))
            selected=nearby_pairs(edges,r['geometry_pairs'])
            if selected:
                options[uri]=selected

        def sources(uri):
            stamp=datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
            folder=output/part/'sources'/stamp.strftime('%Y%m%d_%H%M%S')
            try:
                patches,notice=intake(stamp,folder,True)
            except (OSError,ValueError,KeyError) as exc:
                patches,notice=[],{'error':str(exc)}
            if patches and uri not in pools[split]:
                try:
                    snapshot(registry[uri],folder/'base')
                except (OSError,ValueError,KeyError) as exc:
                    notice={**notice,'base_download_error':str(exc)}
            return uri,(stamp,folder,patches,notice)

        with ThreadPoolExecutor(max_workers=4) as threads:
            observations=dict(threads.map(sources,options))

        @torch.inference_mode()
        def process():
            nonlocal model,aux
            if part=='hold':
                torch.cuda.set_per_process_memory_fraction(.73)
                model,aux=model.cuda().eval(),aux.cuda().eval()
            limits=Resources()
            rows=[]
            for i,r in enumerate(native_cases,1):
                if (output/'PAUSE').is_file():
                    raise InterruptedError('SHARP 归组对照在图像边界暂停')
                uri=r['uri']
                original=r['baseline']
                if part=='hold':
                    joins=[r['geometry_pairs'][0]['ids']] if uri in kept else []
                    guarded=r['arms']['geometry']['score'] if joins else original
                else:
                    joins=expected[uri]['accepted']
                    guarded=expected[uri]['score']
                path=output/part/'rows'/f'{i:03}.json'
                row=read(path)
                if row is None:
                    extra, supported, evidence, reasons=[],[],[],Counter()
                    outcome=guarded
                    if uri in options:
                        stamp,folder,patches,notice=observations[uri]
                        base=registration_for(registry[uri],data,folder,pools[split]) if patches else None
                        if base and base['state']=='display_alignment_supported':
                            source=base['source']
                            _,header,_,_=checked_frame(base['folder']/source['filename'],source,stamp)
                            field=validate_field(base)
                            native=native_mask(uri)
                            parts={key:native==key for pair in options[uri] for key in pair}
                            if not all(a.any() for a in parts.values()):
                                raise ValueError('候选编号不一致')
                            evidence={key:[] for key in parts}
                            for patch in patches:
                                try:
                                    footprint,stats=evaluate_patch(patch,folder,field,header,base['registration'],True)
                                except (OSError,KeyError,ValueError):
                                    reasons['invalid_patch']+=1
                                    continue
                                reasons[stats['state']]+=1
                                if stats['state']!='co_registered':
                                    continue
                                m=patch['metadata']
                                for key,member in parts.items():
                                    overlap=int((footprint&member).sum())
                                    if overlap:
                                        evidence[key].append({'harp':m['HARPNUM'],'noaa_ids':sorted(announced_ids(m['NOAA_ARS'])),
                                            'candidate_fraction':overlap/int(member.sum())})
                            extra,supported=isolated_pairs(options[uri],evidence)
                            if extra:
                                ref=np.load(data.source(registry[uri]['mask_uri']),allow_pickle=False)
                                if pair_regions(native>0,ref,'AR')!=original:
                                    raise ValueError('冻结候选不能逐图复现')
                                table=overlap_table(native,ref,original)
                                if evaluate_groups(table,joins)!=guarded:
                                    raise ValueError('原 SHARP 对照逐图无法复现')
                                outcome=evaluate_groups(table,[*joins,*extra])
                        else:
                            reasons[base['state'] if base else 'no_patch_catalog']+=1
                    a,b=matched_ids(guarded),matched_ids(outcome)
                    row={'uri':uri,'protocol_sha256':stamp_hash,'original':original,'guarded':guarded,'score':outcome,
                         'options':options.get(uri,[]),'supported':supported,'added':extra,'links':evidence,
                         'reasons':dict(reasons),'gained':sorted(b-a),'lost':sorted(a-b)}
                    atomic_json(path,row)
                if row['uri']!=uri or row['protocol_sha256']!=stamp_hash or row['guarded']!=guarded:
                    raise ValueError('逐图缓存版本变化')
                rows.append(row)
                if i%8==0 or i==len(native_cases):
                    atomic_json(output/'progress.json',{'state':'checking','part':part,'processed':i,'total':len(native_cases),
                        'resource':limits.sample() if part=='hold' else None})
            atomic_json(output/f'{part}.json',rows)
            return collect(rows)

        if part=='hold':
            with exclusive(ROOT/'.mdva/training-gpu.lock'):
                return process()
        return process()

    hold=replay('hold')
    if hold['guarded']!=old_hold['result']:
        raise ValueError('冻结留出复现失败')
    atomic_json(output/'hold-selection.json',hold)
    verdict=replay('development') if hold['eligible_for_development'] else None
    if verdict and verdict['guarded']!=old_dev['result']:
        raise ValueError('冻结开发对照复现失败')
    report={'state':'completed','hold':hold,'development':verdict,'test_accessed':False,'deployed':False,
            'protocol_sha256':stamp_hash,'hold_sha256':digest(output/'hold.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    atomic_json(output/'progress.json',{'state':'completed'})
    return report


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','candidate','consensus','geometry','physical','held','development','package','output'):
        cli.add_argument('--'+key,type=Path,required=True)
    args=cli.parse_args()
    args.output=output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc)})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
