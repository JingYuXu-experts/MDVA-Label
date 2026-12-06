"""Compare training-example enrichment against equal-budget matched random draws."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path

import cv2
import numpy as np
import torch

from . import reviewed_train as engine
from .ar_protected_merge import gate
from .ar_training_coverage import group_names
from .ar_weak_view_finetune import EFFECTIVE_BATCH, EPOCHS, LR, ROOT, SEED, evaluate, progress, training_adapter
from .ar_precision import POLICY
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .inference import load_model
from .journal import append, read
from .runtime import configure_environment, digest, exclusive, now, output_path


ARMS = ('matched_control','targeted')
COMMON, CHANGED = 256,128
HARD = ('small','weak_measured_field','weak_measured_small','small_near_limb')
EVALUATION_SPLITS = ('train_hold','development')


def signatures(image):
    return Counter(key for region in image['regions'] for key in group_names(region))


def stratum(image):
    return image['date'][:4],image['registered_field'],min(len(image['regions']),8)


def choose(eligible, group_id, seed):
    rng = np.random.default_rng(seed)
    rows = {r['uri']:r for r in eligible}
    shuffled = [rows[uri] for uri in rng.permutation(sorted(rows)).tolist()]
    metrics = {r['uri']:signatures(r) for r in shuffled}
    selected_identities = Counter()
    strata = defaultdict(list)
    for row in shuffled:
        strata[stratum(row)].append(row)
    target = []
    used = set()
    pairs = []
    for row in shuffled:
        uri = row['uri']
        targets = metrics[uri]
        if uri in used or not (targets['small'] or targets['weak_measured_field']):
            continue
        identities = {r['noaa'] for r in row['regions'] if r['noaa'] is not None
                      and any(g in group_names(r) for g in ('small','weak_measured_field'))}
        if identities and all(selected_identities[k]>=4 for k in identities):
            continue
        comparator = next((r for r in strata[stratum(row)] if r['uri']!=uri and r['uri'] not in used),None)
        if comparator is None:
            continue
        other = comparator['uri']
        selected_identities.update(identities)
        used.update((uri,other))
        target.append(uri)
        pairs.append({'targeted':uri,'matched_control':other,'stratum':list(stratum(row))})
        if len(pairs)==CHANGED:
            break
    common = [r['uri'] for r in shuffled if r['uri'] not in used][:COMMON]
    cohorts = {'matched_control':common+[r['matched_control'] for r in pairs],'targeted':common+target}
    if len(common)!=COMMON or len(pairs)!=CHANGED or len(used)!=2*CHANGED:
        raise ValueError('无法按年份、配准可用性和实例数完成成对抽样')
    count = {}
    for arm,uris in cohorts.items():
        rates = Counter()
        for uri in uris:
            rates.update(metrics[uri])
        count[arm] = {'images':len(uris),'groups':len(set(group_id[uri] for uri in uris)),
                      **{key:rates[key] for key in (*HARD,'all','near_limb','physical_measured')}}
    if (count['targeted']['small']+count['targeted']['weak_measured_field']
            <=1.25*(count['matched_control']['small']+count['matched_control']['weak_measured_field'])):
        raise ValueError('目标抽样没有产生足够的训练曝光差异')
    return {'images':cohorts,'pairs':pairs,'common':common,'counts':count}


def validate_result(folder, report):
    for key,name in (('checkpoint_sha256','last.pt'),('rows_sha256','development-rows.json'),
                     ('quiet_rows_sha256','quiet-rows.json')):
        if report[key]!=digest(folder/name):
            raise ValueError('配对模型结果或权重身份变化')
    return report


def run(dataset, coverage, corpus, cohorts, package, replay, output, cache):
    configure_environment()
    cv2.setNumThreads(1)
    report = read(coverage/'summary.json')
    archive = read(corpus/'summary.json')
    old = read(replay/'s42/summary.json')
    quiet = read(replay/'quiet/summary.json')
    view = read(replay/'s42/protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (report,archive,old,quiet))
            or report['train_sha256']!=digest(coverage/'train.json') or report['misses_sha256']!=digest(coverage/'misses.json')
            or read(coverage/'protocol.json')['manifest_sha256']!=manifest
            or read(coverage/'protocol.json')['cohorts_sha256']!=digest(cohorts) or view['manifest_sha256']!=manifest
            or old['rows_sha256']!=digest(replay/'s42/rows.json') or quiet['rows_sha256']!=digest(replay/'quiet/rows.json')
            or archive['rows_sha256']['hold']!=digest(corpus/'hold.json')):
        raise ValueError('对照数据或权重身份不符')
    train = CachedDataset(dataset,'AR','train',512,cache_root=cache)
    development = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    development_raw = SegmentationDataset(dataset,'AR','validation')
    original = {r['uri']:r for r in train.rows}
    dev = {r['uri']:r for r in development.rows}
    inventory = read(coverage/'train.json')
    coverage_plan = read(cohorts)
    group_id = {uri:i for i,g in enumerate(coverage_plan['groups']) for uri in g['uris']}
    # Exclude the archived hold group's dates and all transitively linked NOAA regions.
    held = {r['uri'] for r in read(corpus/'hold.json')}
    groups_held = {group_id[uri] for uri in held}
    if original.keys()!=group_id.keys() or original.keys()!={r['uri'] for r in inventory} or len(dev)!=276:
        raise ValueError('只能使用原冻结训练与开发图')
    eligible = [r for r in inventory if group_id[r['uri']] not in groups_held]
    split = choose(eligible,group_id,SEED)
    split['training_hold'] = sorted(held)
    split['excluded_hold_groups'] = len(groups_held)
    control = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'s42/rows.json')}
    hold_control = {r['uri']:r['scores']['AR-A0-s42'] for r in read(corpus/'hold.json')}
    quiet_rows = read(replay/'quiet/rows.json')
    if control.keys()!=dev.keys() or len(held)!=96 or len(quiet_rows)!=27:
        raise ValueError('开发和历史宁静期筛查需要沿用既定范围')
    model,card = load_model(package,device='cpu')
    del model
    if card['id']!='AR-A0-s42' or card['weights_sha256']!=quiet['package_sha256']:
        raise ValueError('热启动权重变化')
    lut = view['display_luts'][view['arms'].index('contrast_stronger')]
    plan = output/'protocol.json'
    code = {name:digest(Path(__file__).with_name(name)) for name in
            ('ar_targeted_training.py','ar_training_coverage.py','ar_weak_view_finetune.py','ar_boundary_finetune.py')}
    record = {'code':code,'manifest_sha256':manifest,'selection':split,'weights_sha256':card['weights_sha256'],
              'coverage_sha256':digest(coverage/'summary.json'),'corpus_sha256':digest(corpus/'summary.json'),
              'replay_sha256':digest(replay/'s42/summary.json'),'epochs':EPOCHS,'seed':SEED,'lr':LR,
              'effective_batch':EFFECTIVE_BATCH,'loss':'Same fixed symmetric boundary loss.',
              'training_input':'same original view, only draw composition changes',
              'evaluation':list(EVALUATION_SPLITS),'test_accessed':False}
    if plan.exists() and read(plan)!=record:
        raise ValueError('配对实验协议变化，需要新编号')
    atomic_json(plan,record)
    hold = CachedDataset(dataset,'AR','train',512,cache_root=cache)
    hold.rows = [original[uri] for uri in split['training_hold']]
    advancement = {}
    for arm in ARMS:
        folder = output/arm
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            return progress(output,'paused',arm)
        options = {'id':f'AR-sampling-{arm}-s{SEED}','category':'AR','model':'unet','size':512,'width':32,
                   'loss':'bce','ar_precision_policy':POLICY,'seed':SEED,'micro_batch':2,'effective_batch':EFFECTIVE_BATCH,
                   'min_epochs':EPOCHS,'max_epochs':EPOCHS,'experiment_sha256':digest(plan),'objective':arm}
        train.rows = [original[uri] for uri in split['images'][arm]]
        if read(folder/'status.json',{}).get('state')!='completed':
            progress(output,'training',arm)
            with training_adapter(train,development,package,card,code,lut):
                state = engine.train(options,dataset,folder,resume=(folder/'last.pt').exists())
            if state.get('state')!='completed':
                return progress(output,state['state'],arm)
        reviews = {}
        for name,data,baseline,quiet_samples in [('train_hold',hold,hold_control,[]),
                                                  ('development',development,control,quiet_rows)]:
            progress(output,'evaluating',arm,split=name)
            location = folder if name=='development' else folder/name
            existing = read(location/'development.json')
            if name=='train_hold' and not (location/'last.pt').exists():
                location.mkdir(parents=True,exist_ok=True)
                # Both evaluations share the archived checkpoint rather than serializing weights a second time.
                (location/'last.pt').hardlink_to(folder/'last.pt')
                atomic_json(location/'identity.json',read(folder/'identity.json'))
                atomic_json(location/'status.json',read(folder/'status.json'))
            reviews[name] = (validate_result(location,existing) if existing else
                             evaluate(location,data,package,lut,baseline,quiet_samples,development_raw))
        advancement[arm] = reviews
        append(ROOT/'out/training-20261112-v2','development','AR 训练样本配对',
               f'{arm} 完成 {reviews["development"]["actual_updates"]} 次更新，开发匹配 {reviews["development"]["score"]["matched"]} 处。',
               run_id=options['id'])
    a,b = (advancement[key] for key in ('targeted','matched_control'))
    hold_gate = gate(b['train_hold']['score'],a['train_hold']['score'])
    dev_gate = gate(b['development']['score'],a['development']['score'])
    baseline_gate = gate(old['results']['contrast_stronger']['score'],a['development']['score'])
    screen = a['development']['quiet_candidate_images']<=quiet['enhanced_images_with_candidates']
    final = {'state':'completed','results':advancement,'cohorts':split['counts'],
             'passes_gate':hold_gate and dev_gate and baseline_gate and screen,
             'hold_gate':hold_gate,'development_gate':dev_gate,'historical_baseline_gate':baseline_gate,
             'historical_screen_no_increase':screen,
             'protocol_sha256':digest(plan),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',final)
    progress(output,'completed')
    return final


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','coverage','corpus','cohorts','package','replay','output'):
        p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = p.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            progress(args.output,'failed',error=str(error))
            raise
