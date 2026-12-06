"""Evaluate missing small AR regions using co-registered archival footprints."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image
from safetensors.torch import load_file
import torch

from .ar_candidate_field_evidence import training_pool
from .ar_candidate_review_srs import acquire
from .ar_fragment_candidate import native_candidates
from .ar_fragment_residuals import overlap_table
from .ar_hmi_candidate_neighbors import checked_frame
from .ar_hmi_registration import FILENAME
from .ar_island_identity import evaluate_groups, identity_map
from .ar_new_reference_sharp import announced_ids
from .ar_protected_merge import gate, matched_ids
from .ar_sharp_assist_audit import evaluate_patch, intake
from .ar_srs_geometry_audit import load_coordinates, unique_links
from .ar_training_coverage import validate_field
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_srs_availability import lookup_day, utc
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


MAX_FOOTPRINT = 1024


def isolated(patches, base):
    """No pixel or catalog identity can be shared with competing candidates."""
    counts = Counter(r['noaa'] for r, _ in patches)
    density = np.sum([mask for _, mask in patches], axis=0) if patches else None
    return [(r, mask) for r, mask in patches
            if r['noaa'] and counts[r['noaa']] == 1 and r['area'] <= MAX_FOOTPRINT
            and not np.any(mask & (base > 0)) and not np.any(density[mask] > 1)]


def extend(labels, proposals, reference):
    combined = labels.copy()
    offset = int(labels.max())
    for identity, (_, mask) in enumerate(proposals, offset+1):
        if np.any(combined[mask]):
            raise ValueError('补检意外覆盖了已有候选')
        combined[mask] = identity
    return evaluate_groups(overlap_table(combined, reference, None), [])


def run(dataset, candidate, guarded, neighbor, physical, package, output):
    configure_environment()
    prior = read(neighbor/'summary.json')
    earlier = read(guarded/'summary.json')
    catalog = read(candidate/'candidate.json')
    manifest = digest(dataset/'manifest-hashes.json')
    pools, sources = training_pool(physical, manifest)
    if (not (prior['state'] == 'completed' and earlier['state'] == 'completed')
            or any(r['test_accessed'] for r in (prior, earlier, catalog))
            or catalog['data_sha256'] != manifest
            or prior['protocol_sha256'] != digest(neighbor/'protocol.json')
            or prior['hold_sha256'] != digest(neighbor/'hold.json')
            or earlier['rows_sha256'] != digest(guarded/'rows.json')
            or read(neighbor/'protocol.json')['older_hold_sha256'] != digest(guarded/'summary.json')
            or read(neighbor/'protocol.json')['candidate_sha256'] != digest(candidate/'candidate.json')
            or catalog['auxiliary_sha256'] != digest(candidate/'auxiliary.safetensors')):
        raise ValueError('小区域补检的冻结数据与权重身份不一致')
    data = SegmentationDataset(dataset,'AR','train')
    registry = {r['uri']:r for r in data.rows}
    rows = read(neighbor/'hold.json')
    previous = {r['uri']:r for r in read(guarded/'rows.json')}
    uris = {r['uri'] for r in rows}
    if len(rows) != 96 or len(uris) != 96 or not previous.keys() <= uris:
        raise ValueError('补检必须复用固定训练留出集')
    registered = {r['uri']:pools['train'][r['uri']] for r in rows if r['uri'] in pools['train']}
    protocol = {'code_sha256':digest(__file__),'data_sha256':manifest,'neighbor_sha256':digest(neighbor/'summary.json'),
                'checkpoint_sha256':catalog['anchor_sha256'],'physical_sources':sources,
                'registered':sorted(registered),'maximum_projected_pixels':MAX_FOOTPRINT,
                'arms':['unique_archival_patch','same_prior_noaa_position'],
                'test_accessed':False,'development_accessed':False,'archive_product':True,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan) != protocol:
        raise ValueError('已冻结的补检方案发生变化')
    atomic_json(plan, protocol)
    identity = digest(plan)

    def intake_one(uri):
        observation = utc(registry[uri]['time_utc'])
        stamp = datetime.strptime(FILENAME.fullmatch(Path(uri).name)[1],'%Y%m%d_%H%M%S')
        path = output/'sources'/stamp.strftime('%Y%m%d_%H%M%S')
        try:
            patches, receipt = intake(stamp, path, True)
        except (OSError, ValueError, KeyError) as exc:
            patches, receipt = [], {'error':str(exc)}
        day = lookup_day(observation)
        raw, report, sha = acquire(day, output/'srs', output/'srs')
        return stamp,path,patches,receipt,raw,report,sha

    with ThreadPoolExecutor(max_workers=4) as pool:
        observations = {}
        for index,(uri,result) in enumerate(zip(registered,pool.map(intake_one,registered),strict=True),1):
            observations[uri] = result
            atomic_json(output/'progress.json', {'state':'collecting','registered':index,'total':len(registered)})

    arm_names = protocol['arms']
    evaluated = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        model, card = load_model(package,device='cpu')
        aux, _ = load_model(package,device='cpu')
        if card['weights_sha256'] != catalog['anchor_sha256']:
            raise ValueError('归组基线权重已变化')
        aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
        model, aux = model.cuda().eval(), aux.cuda().eval()
        limits = Resources()
        for i, row in enumerate(rows,1):
            if (output/'PAUSE').is_file():
                raise InterruptedError('在图像边界暂停补检')
            uri = row['uri']
            baseline = row['score']
            path = output/'rows'/f'{i:03}.json'
            evidence = read(path)
            if evidence is None:
                evidence = {'uri':uri,'protocol_sha256':identity,'old':baseline,'arms':{k:baseline for k in arm_names},
                            'selected':{k:[] for k in arm_names},'states':{},'gained':{k:[] for k in arm_names},
                            'lost':{k:[] for k in arm_names},'zero_overlap_gained':{k:[] for k in arm_names}}
                if uri in observations:
                    stamp, source, patches, receipt, raw, report, sha = observations[uri]
                    frame = registered[uri]
                    info = frame['source']
                    _,header,_,_ = checked_frame(frame['folder']/info['filename'],info,stamp)
                    field = validate_field(frame)
                    states = Counter()
                    shapes = []
                    for patch in patches:
                        try:
                            mask, result = evaluate_patch(patch,source,field,header,frame['registration'],True)
                        except (OSError,ValueError,KeyError):
                            states['invalid_patch'] += 1
                            continue
                        states[result['state']] += 1
                        if result['state'] == 'co_registered':
                            m = patch['metadata']
                            ids = announced_ids(m['NOAA_ARS'])
                            shapes.append(({'harp':int(m['HARPNUM']),'noaa':next(iter(ids)) if len(ids)==1 else None,
                                            'area':result['patch_pixels']}, mask))
                    with Image.open(data.source(uri)) as image:
                        native = native_candidates(image,model,aux,catalog['display_lut'],card['config']['size'],'cuda')[0]
                    prior_pairs = [previous[uri]['ids']] if previous.get(uri, {}).get('accepted') else []
                    labels = identity_map(int(native.max()),[*prior_pairs,*row['added']])[native]
                    selection = isolated(shapes,labels)
                    raster = labels.copy()
                    offset = int(labels.max()) + 1
                    for n,(_,mask) in enumerate(selection,offset):
                        raster[mask] = n
                    projected = load_coordinates(raw,report,utc(registry[uri]['time_utc']),header,frame['registration']) if raw else {}
                    associations, _ = unique_links(projected,raster)
                    independent = [(r,m) for n,(r,m) in enumerate(selection,offset) if associations.get(n) == r['noaa'] % 10000]
                    reference = np.load(data.source(registry[uri]['mask_uri']),allow_pickle=False)
                    if extend(labels,[],reference) != baseline:
                        raise ValueError('当前最强训练留出基线未能逐图复算')
                    for kind, proposals in zip(arm_names,(selection,independent),strict=True):
                        score = extend(labels,proposals,reference)
                        gained = matched_ids(score)-matched_ids(baseline)
                        evidence['arms'][kind] = score
                        evidence['gained'][kind] = sorted(gained)
                        evidence['lost'][kind] = sorted(matched_ids(baseline)-matched_ids(score))
                        evidence['zero_overlap_gained'][kind] = sorted(r for r in gained if not np.any((reference==r)&(labels>0)))
                        evidence['selected'][kind] = [r for r,_ in proposals]
                    evidence.update(states=dict(states),catalog=receipt,srs_sha256=sha)
                atomic_json(path,evidence)
            if evidence['uri'] != uri or evidence['old'] != baseline or evidence['protocol_sha256'] != identity:
                raise ValueError('逐图补检记录版本或基线变化')
            evaluated.append(evidence)
            if i%8 == 0 or i == len(rows):
                atomic_json(output/'progress.json', {'state':'checking','processed':i,'total':len(rows),'resource':limits.sample()})

    baseline = totals([row['old'] for row in evaluated])
    results = {}
    for name in arm_names:
        score = totals([row['arms'][name] for row in evaluated])
        counts = {k:sum(len(row[k][name]) for row in evaluated) for k in ('selected','gained','lost','zero_overlap_gained')}
        results[name] = {'score':score,**counts,'pass':not counts['lost'] and gate(baseline,score)}
    atomic_json(output/'cases.json',evaluated)
    summary = {'state':'completed','images':len(rows),'aligned':len(registered),'baseline':baseline,'results':results,
               'protocol_sha256':identity,'cases_sha256':digest(output/'cases.json'),
               'test_accessed':False,'development_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed'})
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','candidate','guarded','neighbor','physical','package','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc)})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc)})
            raise
