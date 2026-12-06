"""Fit conservative AR candidate filtering on training images and verify on development."""

from __future__ import annotations

import argparse
from collections import Counter
from itertools import product
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import find_objects, label

from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_seeded_extent import seeded_growth
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


MODELS = ('AR-A0-s42','AR-A0-s17','AR-A0-s2026')
INPUT_THRESHOLD = .40
MAX_AREAS = (64,128,256,512,1024,2048)
OTHER_FRACTIONS = (.01,.05,.10,.20,.30,.40,.50)
OWN_PEAK = (.60,.70,.80,.90,1.)


def regions(probability, kernel):
    mask = (probability>=.5).astype(np.uint8)
    closed = mask | cv2.morphologyEx(mask,cv2.MORPH_CLOSE,kernel)
    return seeded_growth(closed>0,(cv2.dilate(closed,kernel)>0)&(probability>=INPUT_THRESHOLD))


def describe(probabilities, reference, primary, kernel):
    owned = probabilities[primary]
    other = np.maximum.reduce([v for k,v in probabilities.items() if k!=primary])
    binary = regions(owned,kernel)
    raster,count = label(binary)
    baseline = pair_regions(binary,reference,'AR')
    assert count==baseline['candidates']
    matched = {item['candidate'] for item in baseline['matching_regions']}
    entries = []
    for identity,area in enumerate(find_objects(raster),1):
        mask = raster[area]==identity
        values = owned[area][mask]
        alternate = other[area][mask]
        entirely_outside = not bool((reference[area][mask]>0).any())
        entries.append({'component':identity,'area':int(mask.sum()),
                        'primary_p90':float(np.quantile(values,.90)),
                        'alternate_fraction_ge_040':float(np.mean(alternate>=INPUT_THRESHOLD)),
                        'matched':identity in matched,'no_reference_overlap':entirely_outside})
    return entries,raster,baseline


def reject(row, policy):
    return (row['area']<=policy[0] and row['alternate_fraction_ge_040']<=policy[1]
            and row['primary_p90']<=policy[2])


def fit(samples):
    """Keep all components touching a training reference before maximizing suppression."""
    applicable = []
    for option in product(MAX_AREAS,OTHER_FRACTIONS,OWN_PEAK):
        cuts = [r for r in samples if reject(r,option)]
        if any(not r['no_reference_overlap'] for r in cuts):
            continue
        applicable.append((len(cuts),option))
    if not applicable:
        return (0,0.,0.),0
    amount,choice = max(applicable,key=lambda item:(item[0],*[-x for x in item[1]]))
    return choice,amount


def probability(diagnostic, record, checkpoint, mask_uri):
    artifact = diagnostic/'probabilities'/record['run_id']/(record['sample_id']+'.npy')
    if (record['checkpoint_sha256']!=checkpoint or record['mask_uri']!=mask_uri
            or digest(artifact)!=record['probability_sha256']):
        raise ValueError('预测权重、参考或概率缓存身份改变')
    pixels = np.load(artifact,allow_pickle=False)
    if pixels.shape!=(1024,1024) or not np.isfinite(pixels).all() or (pixels<0).any() or (pixels>1).any():
        raise ValueError('缓存概率或网格无效')
    return pixels


def run(dataset, diagnostic, prior, replication, output):
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    identity = read(diagnostic/'identity.json')
    s42,other = read(prior/'summary.json'),read(replication/'summary.json')
    if (any(r['test_accessed'] for r in (identity,s42,other)) or not other['both_archived_seeds_pass']
            or s42['rows_sha256']!=digest(prior/'rows.json')):
        raise ValueError('需要可核验且未接触盲测的范围补全基线')
    baseline = {'AR-A0-s42':s42['results']['0.4'],
                **{m:other['results'][m]['candidate'] for m in MODELS[1:]}}
    checkpoints = {r['id']:r['checkpoint_sha256'] for r in identity['checkpoints'] if r['id'] in MODELS}
    index_file = diagnostic/'case-index.json'
    records = {split:{name:{} for name in MODELS} for split in ('train','validation')}
    for r in read(index_file):
        for split,subset in (('train','train_fit_sample'),('validation','validation')):
            if r['run_id'] in MODELS and r['split']==split and r['diagnostic_subset']==subset:
                records[split][r['run_id']][r['uri']] = r
    for split,count in (('train',30),('validation',276)):
        slices = records[split]
        if len(slices[MODELS[0]])!=count or any(v.keys()!=slices[MODELS[0]].keys() for v in slices.values()):
            raise ValueError('训练及验证图不在三个权重间配对')
    protocol = {'code_sha256':digest(__file__),'dataset_sha256':digest(dataset/'manifest-hashes.json'),
                'diagnostic_index_sha256':digest(index_file),'prior_sha256':digest(prior/'summary.json'),
                'replication_sha256':digest(replication/'summary.json'),'models':checkpoints,
                'grids':[list(x) for x in (MAX_AREAS,OTHER_FRACTIONS,OWN_PEAK)],
                'selection':'Train only; no removed component may overlap any annotated region; select largest safe number.',
                'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('对照身份改变，使用新目录')
    atomic_json(plan,protocol)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    train_features = []
    policy = None
    scored = {name:[] for name in MODELS}
    for split in ('train','validation'):
        data = SegmentationDataset(dataset,'AR',split)
        verified = {row['uri']:row for row in data.rows}
        snippets = records[split]
        if not snippets[MODELS[0]].keys()<=verified.keys():
            raise ValueError('样本与冻结数据不符')
        if split=='validation':
            policy,removed = fit(train_features)
            atomic_json(output/'fitted-policy.json',{'policy':list(policy),'training_candidates':len(train_features),
                          'training_candidates_removed':removed,'fit_images':30,'fitting_used_validation':False,
                          'unmatched_or_unannotated_meaning':'Not physical absence; rejected candidates remain research audit records.'})
        for number,uri in enumerate(sorted(snippets[MODELS[0]]),1):
            row = verified[uri]
            pcs = {name:probability(diagnostic,snippets[name][uri],checkpoints[name],row['mask_uri']) for name in MODELS}
            reference = np.load(data.source(row['mask_uri']),allow_pickle=False)
            for name in MODELS:
                features,ids,before = describe(pcs,reference,name,kernel)
                if split=='train':
                    train_features.extend(features)
                    continue
                hits = [v for v in features if reject(v,policy)]
                keep = np.ones(len(features)+1,dtype=bool)
                keep[0] = False
                keep[[r['component'] for r in hits]] = False
                after = pair_regions(keep[ids],reference,'AR')
                if matched_ids(after)-matched_ids(before):
                    # Assignments can change when ties resolve differently; do not interpret that as a new detection.
                    if after['matched']>before['matched']:
                        raise ValueError('移除整块不得提高最优匹配数量')
                scored[name].append({'uri':uri,'date':row['date'],'baseline':before,'filtered':after,'removed':hits,
                                'paired_reference_losses':sorted(matched_ids(before)-matched_ids(after))})
            if number%32==0:
                atomic_json(output/'progress.json',{'state':split,'images':number,'total':len(snippets[MODELS[0]]),'updated_utc':now()})
    comparisons = {}
    for name,rows in scored.items():
        original,new = (totals([r[k] for r in rows]) for k in ('baseline','filtered'))
        if any(original.get(k)!=baseline[name].get(k) for k in ('matched','unmatched','candidates','references')):
            raise ValueError('冻结的范围补全基线未复算')
        row_file = output/(name+'.json')
        atomic_json(row_file,rows)
        cuts = Counter(bool(r['no_reference_overlap']) for row in rows for r in row['removed'])
        comparisons[name] = {'baseline':original,'filtered':new,'removed_had_reference_overlap':cuts[False],
                             'removed_no_reference_overlap':cuts[True],'gate':gate(original,new),
                             'rows_sha256':digest(row_file)}
    result = {'state':'completed','comparisons':comparisons,'all_three_pass':all(s['gate'] for s in comparisons.values()),
              'fitted_policy_sha256':digest(output/'fitted-policy.json'),'protocol_sha256':digest(plan),
              'test_accessed':False,'released':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','diagnostic','prior','replication','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
