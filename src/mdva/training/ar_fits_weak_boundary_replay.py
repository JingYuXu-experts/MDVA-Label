"""Compare two display mappings of aligned HMI fields against frozen AR region matches."""

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_field_evidence import training_pool
from .ar_fragment_candidate import native_candidates
from .ar_hmi_registration import DISPLAY_RADIUS, SIZE
from .ar_polarity_equivariance import report, touches_other
from .ar_protected_merge import matched_ids
from .ar_training_coverage import LIMB_RADIUS, SMALL_PIXELS, WEAK_FIELD, validate_field
from .ar_unlabelled_core_probe import MODES, view
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


def protected_growth(original, alternate):
    """Allow a bounded extension to one existing region, without replacing or joining any."""
    result = original.copy()
    count = np.bincount(original.ravel())
    actions = []
    for identity, box in enumerate(find_objects(alternate), 1):
        cut = alternate[box] == identity
        anchor = original[box]
        hits, areas = np.unique(anchor[cut & (anchor > 0)], return_counts=True)
        if len(hits) != 1:
            continue
        target, common = int(hits[0]), int(areas[0])
        size = int(cut.sum())
        added = size - common
        if (not added or common < .8 * count[target] or common < .55 * size
                or np.count_nonzero(result == target) + added > 1.5 * count[target]
                or touches_other(result, box, cut, target)):
            continue
        result[box][cut] = target
        actions.append({'anchor':target, 'box':[(s.start,s.stop) for s in box], 'pixels':added})
    if label(result > 0)[1] != int(original.max()):
        raise ValueError('扩展改变了独立候选数量')
    return result, actions


def reference_groups(reference, field):
    groups = {'small':[], 'limb':[], 'weak':[]}
    ids, inverse = np.unique(reference, return_inverse=True)
    native = np.where(reference > 0, inverse.reshape(reference.shape) + 1, 0)
    for identity, box in enumerate(find_objects(native), 1):
        if box is None:
            continue
        cut = native[box] == identity
        original = int(ids[identity - 1])
        if cut.sum() < SMALL_PIXELS:
            groups['small'].append(original)
        rows, cols = np.nonzero(cut)
        center = (SIZE - 1) / 2
        if np.hypot(cols.mean() + box[1].start - center, rows.mean() + box[0].start - center) >= LIMB_RADIUS * DISPLAY_RADIUS:
            groups['limb'].append(original)
        values = field[box][cut]
        finite = np.isfinite(values)
        if finite.mean() >= .95 and np.quantile(np.abs(values[finite]), .95) <= WEAK_FIELD:
            groups['weak'].append(original)
    return groups


def compare(rows, arms):
    result = report(rows, arms)
    paired = [r for r in rows if r['field_sha256']]
    result['paired'] = report(paired, arms)
    result['strata'] = {}
    for group in ('small', 'limb', 'weak'):
        result['strata'][group] = {
            'references':sum(len(r['groups'][group]) for r in paired),
            **{name:sum(len(matched_ids(r['baseline'] if name == 'baseline' else r['arms'][name]['score'])
                            .intersection(r['groups'][group])) for r in paired)
               for name in ('baseline', *arms)}}
    return result


def run(dataset, candidate, transfer, physical, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    version, receipt = read(candidate/'candidate.json'), read(candidate/'summary.json')
    baseline = read(transfer/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (version,receipt,baseline))
            or version['source_sha256'] != digest(transfer/'summary.json') or version['data_sha256'] != manifest
            or version['auxiliary_sha256'] != digest(candidate/'auxiliary.safetensors')
            or receipt['version_sha256'] != digest(candidate/'candidate.json')
            or receipt['rows_sha256'] != digest(candidate/'masks.json')
            or baseline['development_sha256'] != digest(transfer/'development.json')
            or any(digest(Path(__file__).with_name(k)) != v for k,v in version['code'].items())):
        raise ValueError('冻结磁图、模型或候选指纹变化')
    fields, sources = training_pool(physical, manifest)
    supplemental = 'asinh_protected_growth'
    names = (*MODES, supplemental)
    plan = {'candidate_sha256':receipt['version_sha256'], 'baseline_sha256':version['source_sha256'],
            'hold_sha256':digest(transfer/'hold.json'), 'development_sha256':baseline['development_sha256'],
            'manifest_sha256':manifest, 'fields':sources, 'arms':list(names),
            'code':{n:digest(Path(__file__).with_name(n)) for n in (Path(__file__).name,
                'ar_unlabelled_core_probe.py', 'ar_new_reference_intake.py', 'recognition_approximate_audit.py')},
            'scope':'Full paired boundary diagnostic. Unpaired predictions unchanged. Growth eligible only after hold gate.',
            'test_accessed':False, 'calibration_accessed':False, 'deployed':False}
    plan_file = output/'protocol.json'
    if plan_file.exists() and read(plan_file) != plan:
        raise ValueError('配对实验协议已改变')
    atomic_json(plan_file, plan)
    plan_sha = digest(plan_file)
    masks = {r['uri']:r for r in read(candidate/'masks.json')}
    primary, card = load_model(package, device='cpu')
    auxiliary, _ = load_model(package, device='cpu')
    if card['weights_sha256'] != version['anchor_sha256'] or card['id'] != version['anchor_id']:
        raise ValueError('主模型指纹变化')
    auxiliary.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'), device='cpu'))
    limits = Resources()

    @torch.inference_mode()
    def predict(shown):
        return native_candidates(shown, primary, auxiliary, version['display_lut'],card['config']['size'],'cuda')[0]

    def replay(part, arms):
        split = 'train' if part == 'hold' else 'validation'
        data = SegmentationDataset(dataset, 'AR', split)
        index = {r['uri']:r for r in data.rows}
        frozen = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/f'{part}.json')}
        if (len(frozen) != (96 if part == 'hold' else 276) or not set(frozen) <= set(index)
                or totals(list(frozen.values())) != baseline[part]['arms']['with_short_fallback']['score']):
            raise ValueError('评价清单不同于冻结对照')
        rows = []
        for n,(uri,original) in enumerate(frozen.items(), 1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停实测输入对照')
            path = output/part/f'{n:03}.json'
            row = read(path)
            field_record = fields[split].get(uri)
            field_sha = field_record['array_sha256'] if field_record else None
            if row is None:
                runs = {k:{'score':original, 'gained':[], 'lost':[], 'actions':[]} for k in arms}
                groups = {}
                if field_record:
                    reference = np.load(data.source(index[uri]['mask_uri']), allow_pickle=False)
                    data.source(uri)
                    if part == 'hold':
                        with Image.open(data.source(uri)) as picture:
                            anchor = predict(picture.convert('L'))
                    else:
                        mask_path = candidate/masks[uri]['asset']
                        if digest(mask_path) != masks[uri]['mask_sha256']:
                            raise ValueError('冻结候选掩膜变化')
                        with Image.open(mask_path) as picture:
                            anchor = np.asarray(picture, dtype=np.uint16)
                    if pair_regions(anchor > 0,reference,'AR') != original:
                        raise ValueError(f'未复现的逐图基准 {uri}')
                    field = validate_field(field_record)
                    if field.shape != reference.shape or field.shape != (SIZE, SIZE):
                        raise ValueError('实测磁场配准网格与参考不一致')
                    groups = reference_groups(reference, field)
                    alternatives = {k:predict(view(field,k)) for k in MODES}
                    if supplemental in arms:
                        alternatives[supplemental], runs[supplemental]['actions'] = protected_growth(anchor, alternatives['asinh_review'])
                    old = matched_ids(original)
                    for k,mask in alternatives.items():
                        score = pair_regions(mask > 0,reference,'AR')
                        new = matched_ids(score)
                        runs[k].update(score=score, gained=sorted(new-old), lost=sorted(old-new))
                row = {'uri':uri, 'baseline':original, 'arms':runs, 'groups':groups,
                       'field_sha256':field_sha, 'protocol_sha256':plan_sha}
                atomic_json(path, row)
            if (row['protocol_sha256'] != plan_sha or row['field_sha256'] != field_sha
                    or row['uri'] != uri or set(row['arms']) != set(arms)):
                raise ValueError('已缓存结果身份变化')
            rows.append(row)
            if n % 8 == 0 or n == len(frozen):
                atomic_json(output/'progress.json', {'state':'evaluating','part':part,'processed':n,
                    'total':len(frozen),'resource':limits.sample()})
        atomic_json(output/f'{part}.json', rows)
        return compare(rows, arms)

    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        primary, auxiliary = primary.cuda().eval(), auxiliary.cuda().eval()
        hold = replay('hold', names)
        selected = hold['arms'][supplemental]['passes_gate']
        atomic_json(output/'hold-selection.json', {'selected':selected, **hold})
        dev = replay('development', names if selected else MODES)
    result = {'state':'completed', 'hold':hold, 'development':dev, 'growth_passed_hold':selected,
              'growth_passed_development':selected and dev['arms'][supplemental]['passes_gate'],
              'protocol_sha256':plan_sha, 'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json', result)
    atomic_json(output/'progress.json', {'state':'completed','updated_utc':result['updated_utc']})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','physical','package','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output, args.dataset)
    with exclusive(args.output/'study.lock'):
        run(**vars(args))
