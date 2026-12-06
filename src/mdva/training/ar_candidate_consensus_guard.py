"""Check whether agreement across fitted seeds safely reduces AR fragment review."""

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import label
import torch

from .ar_fragment_candidate import native_candidates
from .ar_fragment_residuals import overlap_table
from .ar_island_identity import decisions, evaluate_groups, pair_features
from .ar_protected_merge import gate, matched_ids
from .ar_safe_island_pairing import features_with_context
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARM_NAMES = ('geometry', 'protect_separate', 'require_joint', 'joint_override')


def teacher_votes(native, teacher_masks, edges):
    """Compare component identity, requiring mutual coverage for a separate vote."""
    q = np.asarray(native).ravel().astype(np.int64)
    n = int(q.max()) + 1
    current = np.bincount(q, minlength=n)[1:]
    solo = np.zeros(n-1, dtype=np.int32)
    votes = {tuple(e['ids']):{'same':0, 'separate':0} for e in edges}
    for view in teacher_masks:
        raster,m = label(view)
        if not m or n == 1:
            continue
        hits = np.bincount(q*(m+1) + raster.ravel(), minlength=n*(m+1)).reshape(n,m+1)
        areas = hits.sum(axis=0)[1:]
        overlap = hits[1:,1:]
        consistent = (overlap >= .65*current[:,None]) & (overlap >= .55*areas[None,:])
        solo += np.any(consistent,axis=1)
        for (a,b),record in votes.items():
            left,right = a-1,b-1
            la,ra = current[left],current[right]
            left_hits,right_hits = overlap[left],overlap[right]
            shared = (left_hits >= .65*la) & (right_hits >= .65*ra) & (left_hits+right_hits >= .55*areas)
            left_distinct = consistent[left] & (right_hits <= .15*ra)
            right_distinct = consistent[right] & (left_hits <= .15*la)
            if shared.any():
                record['same'] += 1
            elif left_distinct.any() and right_distinct.any():
                record['separate'] += 1
    return solo.tolist(), votes


def pair_actions(edges, votes, model, cutoff):
    purely_geometric = decisions(edges,model,cutoff)
    protected = decisions([e for e in edges if votes[tuple(e['ids'])]['separate']<2],model,cutoff)
    corroborated = [e for e in edges if votes[tuple(e['ids'])]['same']>=1 and votes[tuple(e['ids'])]['separate']==0]
    required = decisions(corroborated,model,cutoff)
    robust = sorted((e['ids'] for e in corroborated if votes[tuple(e['ids'])]['same']>=2),
                    key=lambda p:(-votes[tuple(p)]['same'],p))
    promoted = []
    used = set()
    for pair in (*robust,*required):
        if used.isdisjoint(pair):
            promoted.append(pair)
            used.update(pair)
    return dict(zip(ARM_NAMES,(purely_geometric,protected,required,promoted),strict=True))


def review_priority(category, observation, votes):
    if category != 'no_reference_overlap':
        return 'reference_boundary'
    state = observation['status'] if observation else ''
    if state in ('priority_independent_review','check_extent_of_known_region'):
        return 'verified_active_context'
    if state == 'persistent_field_pending_identity':
        return 'persistent_unassigned'
    if votes >= 2:
        return 'model_agreement_only'
    return 'insufficient_evidence'


def load_view_rows(corpus, receipt, part, expected):
    f = corpus/f'{part}.json'
    if digest(f) != receipt['rows_sha256'][part]:
        raise ValueError('归档权重逐图清单发生变化')
    rows = {r['uri']:r for r in read(f)}
    if set(rows) != set(expected) or len(rows) != len(expected):
        raise ValueError('归档权重的图像范围与对照不符')
    return rows


def masks_for(corpus, part, row):
    path = corpus/part/row['file']
    if not path.resolve().is_relative_to((corpus/part).resolve()) or digest(path)!=row['geometry_sha256']:
        raise ValueError('归档权重掩膜身份变化')
    with np.load(path,allow_pickle=False) as f:
        masks = f['masks']
    if masks.shape != (3,1024,128):
        raise ValueError('归档权重图像网格不同')
    return np.unpackbits(masks,axis=2).astype(bool)


def summarize(rows, choices):
    original = totals([r['baseline'] for r in rows])
    findings = {}
    for name in choices:
        cases = [r['arms'][name] for r in rows]
        outcome = totals([r['score'] for r in cases])
        lost = sum(len(r['lost']) for r in cases)
        findings[name] = {'score':outcome,'gained':sum(len(r['gained']) for r in cases),'lost':lost,
                          'joins':sum(len(r['pairs']) for r in cases),'qualified':not lost and gate(original,outcome)}
    return {'images':len(rows),'baseline':original,'arms':findings}


def evaluate_row(uri, native, gray, raw_teacher, baseline, reference, model, cutoff, choices):
    edges = list(features_with_context(pair_features(native,gray)))
    solo,votes = teacher_votes(native, raw_teacher, edges)
    actions = pair_actions(edges,votes,model,cutoff)
    arms = {}
    if choices:
        table = overlap_table(native,reference,baseline)
        if evaluate_groups(table,[]) != baseline:
            raise ValueError('区域分组评价与冻结逐图对照不一致')
        old = matched_ids(baseline)
        for name in choices:
            pairs = actions[name]
            score = evaluate_groups(table,pairs)
            new = matched_ids(score)
            arms[name] = {'score':score,'pairs':pairs,'gained':sorted(new-old),'lost':sorted(old-new)}
    return {'uri':uri,'baseline':baseline,'arms':arms,'solo_votes':solo,
            'geometry_pairs':[{'ids':ids,**votes[tuple(ids)]} for ids in actions['geometry']]}


def audit_dev(targets, evidence, evaluated, date_by_uri):
    evidence_map = {(r['uri'],r['candidate']):r for r in evidence}
    known = {(r['uri'],c['id']) for r in targets for c in r['unmatched'] if c['category']=='no_reference_overlap'}
    if set(evidence_map)!=known or len(known)!=len(evidence):
        raise ValueError('交叉观测和无参考重叠候选无法一对一对应')
    audit = []
    found = {r['uri']:r for r in evaluated}
    for image in targets:
        uri = image['uri']
        item = found[uri]
        for candidate in image['unmatched']:
            identity = candidate['id']
            votes = item['solo_votes'][identity-1]
            saved = evidence_map.get((uri,identity))
            evidence = None if not saved else {'scope':saved['status'],'prior_field':saved['prior_field'],
                'prior_uri':saved['prior_uri'],'bulletin_state':saved['bulletin_state'],
                'nearby_prior_srs':saved['nearby_prior_srs'],'gain_gauss':saved['gain_gauss']}
            audit.append({**candidate,'uri':uri,'date':date_by_uri[uri],'independent_model_votes':votes,
                          'priority':review_priority(candidate['category'],saved,votes),'observation':evidence})
    return audit


@torch.inference_mode()
def run(dataset, candidate, transfer, corpus, geometry, residuals, observations, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    release, index = read(candidate/'candidate.json'), read(candidate/'summary.json')
    history, mentor = read(transfer/'summary.json'), read(corpus/'summary.json')
    prior, complaints, physical = (read(p/'summary.json') for p in (geometry,residuals,observations))
    plan_data = read(corpus/'protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (release,index,history,mentor,prior,complaints,physical,plan_data))
            or release['data_sha256']!=manifest or plan_data['manifest_sha256']!=manifest
            or release['source_sha256']!=digest(transfer/'summary.json')
            or index['version_sha256']!=digest(candidate/'candidate.json')
            or complaints['version_sha256']!=index['version_sha256']
            or release['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or index['rows_sha256']!=digest(candidate/'masks.json')
            or history['development_sha256']!=digest(transfer/'development.json')
            or mentor['protocol_sha256']!=digest(corpus/'protocol.json')
            or prior['protocol_sha256']!=digest(geometry/'protocol.json')
            or prior['development_baseline']!=history['development']['arms']['with_short_fallback']['score']
            or complaints['rows_sha256']!=digest(residuals/'rows.json')
            or physical['rows_sha256']!=digest(observations/'rows.json')
            or any(digest(Path(__file__).with_name(k))!=h for k,h in release['code'].items())):
        raise ValueError('候选、权重归档或复核记录与冻结来源不符')
    original_rule = prior['arms']['recover_only']
    model,cutoff = original_rule['model'],float(original_rule['threshold'])
    plan = {'manifest_sha256':manifest,'candidate_sha256':index['version_sha256'],
            'geometry_sha256':digest(geometry/'summary.json'),'corpus_sha256':digest(corpus/'summary.json'),
            'recheck_sha256':digest(observations/'summary.json'),'residuals_sha256':complaints['rows_sha256'],
            'hold_sha256':digest(transfer/'hold.json'),'development_sha256':history['development_sha256'],
            'code_sha256':digest(__file__),'arms':list(ARM_NAMES),'cutoff':cutoff,
            'vote_thresholds':{'mutual_reference':.65,'mutual_candidate':.55,'separate_cross':.15},
            'scope':'For grouping, use frozen masks from three training seeds. Select on training hold only. Audit all unchanged development candidates.',
            'test_accessed':False,'deployed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('跨权重保护规则发生变化')
    atomic_json(path,plan)
    sha = digest(path)
    source_masks = {r['uri']:r for r in read(candidate/'masks.json')}
    net,card = load_model(package,device='cpu')
    auxiliary,_ = load_model(package,device='cpu')
    if card['weights_sha256'] != release['anchor_sha256'] or card['id']!=release['anchor_id']:
        raise ValueError('主权重和冻结候选不一致')
    auxiliary.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))

    def batch(part, choices):
        source = SegmentationDataset(dataset,'AR','train' if part=='hold' else 'validation')
        records = {r['uri']:r for r in source.rows}
        expected = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/f'{part}.json')}
        if (totals(list(expected.values())) != history[part]['arms']['with_short_fallback']['score']
                or len(expected)!=(96 if part=='hold' else 276) or not set(expected)<=set(records)):
            raise ValueError('原协议逐图集合变更')
        views = load_view_rows(corpus,mentor,part,expected)
        rows = []
        resources = Resources()
        for i,(uri,baseline) in enumerate(expected.items(),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('当前分析已暂停，可从逐图缓存恢复')
            f = output/part/f'{i:03}.json'
            row = read(f)
            if row is None:
                with Image.open(source.source(uri)) as image:
                    gray = image.convert('L')
                    if part=='hold':
                        native,_ = native_candidates(gray,net,auxiliary,release['display_lut'],card['config']['size'],'cuda')
                    else:
                        registered = source_masks[uri]
                        dest = candidate/registered['asset']
                        if digest(dest)!=registered['mask_sha256']:
                            raise ValueError('候选区域文件改变')
                        with Image.open(dest) as export:
                            native = np.asarray(export)
                ref = None
                if choices:
                    ref = np.load(source.source(records[uri]['mask_uri']),allow_pickle=False)
                    if pair_regions(native>0,ref,'AR') != baseline:
                        raise ValueError(f'未能复现已有候选 {uri}')
                row = evaluate_row(uri,native,np.asarray(gray),masks_for(corpus,part,views[uri]),baseline,ref,
                                   model,cutoff,choices)
                row['protocol_sha256'] = sha
                atomic_json(f,row)
            if row['uri']!=uri or row['protocol_sha256']!=sha or set(row['arms'])!=set(choices):
                raise ValueError('逐图结果发生身份冲突')
            rows.append(row)
            if i%16==0 or i==len(expected):
                usage = resources.sample() if part=='hold' else None
                atomic_json(output/'progress.json',{'state':'evaluating','part':part,'processed':i,'total':len(expected),'resource':usage})
        atomic_json(output/f'{part}.json',rows)
        return rows, {u:records[u]['date'] for u in expected}

    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        net,auxiliary = net.cuda().eval(),auxiliary.cuda().eval()
        held,_ = batch('hold',ARM_NAMES)
    del net,auxiliary
    hold = summarize(held,ARM_NAMES)
    expect = original_rule['hold'][str(cutoff)]
    if any(hold['arms']['geometry'][k]!=expect[k] for k in ('score','gained','lost','joins')):
        raise ValueError('已登记的几何策略未能复现')
    selected = [name for name in ARM_NAMES[1:] if hold['arms'][name]['qualified']]
    atomic_json(output/'hold-selection.json',{'selected':selected,**hold})
    dev, dates = batch('development',selected)
    catalog = audit_dev(read(residuals/'rows.json'),read(observations/'rows.json'),dev,dates)
    if len(catalog)!=history['development']['arms']['with_short_fallback']['score']['unmatched']:
        raise ValueError('复核资料少于冻结未匹配候选')
    atomic_json(output/'review-catalog.json',catalog)
    result = {'state':'completed','selected':selected,'hold':hold,
        'development':summarize(dev,selected) if selected else None,
        'review':{'candidates':len(catalog),'images':len({row['uri'] for row in catalog}),
                  'priority':dict(Counter(r['priority'] for r in catalog)),
                  'with_model_support':sum(r['independent_model_votes']>=2 for r in catalog)},
        'protocol_sha256':sha,'catalog_sha256':digest(output/'review-catalog.json'),
        'rows_sha256':{part:digest(output/f'{part}.json') for part in ('hold','development')},
        'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':result['updated_utc']})
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','corpus','geometry','residuals','observations','package','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            run(**vars(args))
        except InterruptedError as exc:
            atomic_json(args.output/'progress.json',{'state':'paused','reason':str(exc),'updated_utc':now()})
        except Exception as exc:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(exc),'updated_utc':now()})
            raise
