"""Run a paired, resume-safe AR fine-tune using fixed symmetric display remapping."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import label
import torch

from . import reviewed_train as engine
from .ar_bfloat16 import PRECISION, use_bfloat16
from .ar_boundary_finetune import EPOCHS, LR, ROOT, SEED, FixedAdamRate, boundary_loss
from .ar_candidate_consensus import regions
from .ar_precision import POLICY
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_scale_study import cohort_rows
from .ar_weak_contrast_replay import predict
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fast_data import DEFAULT_CACHE, CachedDataset
from .inference import load_model
from .journal import append, read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ARMS = ('warm_control','weak_view')
EFFECTIVE_BATCH = 8


def remapped_row(index,epoch):
    """Each image has two remapped and two unchanged exposures over four epochs."""
    return (index+epoch)%2 == 0


class MixedViews:
    def __init__(self,data,lut,epoch):
        self.data = data
        self.rows = data.rows
        self.lut = lut
        self.epoch = epoch

    def __len__(self):
        return len(self.data)

    def __getitem__(self,index):
        item = self.data[index]
        if remapped_row(index,self.epoch):
            with Image.open(self.data.source(self.rows[index]['uri'])) as file:
                converted = file.convert('L').point(self.lut)
                pixel = np.asarray(converted.resize((512,512),Image.Resampling.BILINEAR),dtype=np.float32)/255.
            item['image'] = torch.from_numpy(pixel[None])
        return item


@contextmanager
def training_adapter(training,validation,package,card,code,lut):
    saved = engine.SegmentationDataset,engine.architecture,engine.loss_value,engine.code_identity,engine.torch,engine.loader_for

    def select(_dataset,category,split,size):
        if category!='AR' or split not in ('train','validation') or size!=512:
            raise ValueError('只允许同一训练和开发集磁图')
        return training if split=='train' else validation

    def initialize(_config):
        model,_ = load_model(package,device='cpu')
        return use_bfloat16(model),{'warm_weights_sha256':card['weights_sha256'],'compute_revision':PRECISION}

    def loader(data,config,epoch,micro_batch):
        if config['objective']=='weak_view':
            data = MixedViews(data,lut,epoch)
        return saved[5](data,config,epoch,micro_batch)

    engine.SegmentationDataset = select
    engine.architecture = initialize
    engine.loss_value = boundary_loss
    engine.code_identity = lambda: {**saved[3](),**code}
    engine.torch = FixedAdamRate()
    engine.loader_for = loader
    try:
        yield
    finally:
        engine.SegmentationDataset,engine.architecture,engine.loss_value,engine.code_identity,engine.torch,engine.loader_for = saved


def evaluate(folder,data,package,lut,baseline,quiet,quiet_data):
    checkpoint = folder/'last.pt'
    history = engine.load_checkpoint(checkpoint)
    expected = EPOCHS*384//EFFECTIVE_BATCH
    steps = {int(s['step'].item()) for s in history['optimizer']['state'].values()}
    if (history['identity']!=read(folder/'identity.json') or steps!={expected} or history['epoch']!=EPOCHS
            or read(folder/'status.json')['state']!='completed'):
        raise ValueError('两组必须完成相同的四轮、192次有效优化')
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows,screen = [],[]
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        engine.seed_all(SEED)
        torch.cuda.set_per_process_memory_fraction(.75)
        torch.cuda.reset_peak_memory_stats()
        resource = Resources('cuda')
        model,card = load_model(package,device='cpu')
        model.load_state_dict(history['model'])
        del history
        model = model.cuda().eval()
        size = card['config']['size']
        for index,item in enumerate(data.rows,1):
            uri = item['uri']
            with Image.open(data.source(uri)) as im:
                p = predict(model,im.convert('L').point(lut),size,'cuda')
            ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
            score = pair_regions(regions(p,kernel),ref,'AR')
            previous,after = matched_ids(baseline[uri]),matched_ids(score)
            rows.append({'uri':uri,'date':item['date'],'score':score,
                         'gained':sorted(after-previous),'lost':sorted(previous-after)})
            if index%32==0:
                resource.sample()
        for item in quiet:
            path = quiet_data.source(item['uri'])
            if digest(path)!=item['image_sha256']:
                raise ValueError('历史宁静期筛查图身份变化')
            with Image.open(path) as im:
                p = predict(model,im.convert('L').point(lut),size,'cuda')
            candidates = label(regions(p,kernel))[1]
            screen.append({'date':item['date'],'candidates':candidates})
        usage = resource.sample()
    atomic_json(folder/'development-rows.json',rows)
    atomic_json(folder/'quiet-rows.json',screen)
    result = {'score':totals([r['score'] for r in rows]),'gained':sum(len(r['gained']) for r in rows),
              'lost':sum(len(r['lost']) for r in rows),'checkpoint_sha256':digest(checkpoint),'actual_updates':expected,
              'rows_sha256':digest(folder/'development-rows.json'),'quiet_rows_sha256':digest(folder/'quiet-rows.json'),
              'quiet_candidate_images':sum(r['candidates']>0 for r in screen),'quiet_images':len(screen),
              'resource':usage,'test_accessed':False}
    atomic_json(folder/'development.json',result)
    return result


def run(dataset,package,cohort,replay,extent,output,cache):
    configure_environment()
    cv2.setNumThreads(1)
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise ValueError('这组固定使用 RTX 5060 的 BF16 训练')
    output = output_path(output,dataset)
    previous,origin = (read(replay/'s42'/name) for name in ('summary.json','protocol.json'))
    expanded = read(extent/'summary.json')
    quiet = read(replay/'quiet/summary.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (previous,expanded,quiet))
            or previous['protocol_sha256']!=digest(replay/'s42/protocol.json')
            or previous['rows_sha256']!=digest(replay/'s42/rows.json')
            or expanded['rows_sha256']!=digest(extent/'rows.json')
            or quiet['rows_sha256']!=digest(replay/'quiet/rows.json')
            or origin['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('冻结开发对照、宁静期筛查或数据清单身份不符')
    baseline = {r['uri']:r['arms']['contrast_stronger']['score'] for r in read(replay/'s42/rows.json')}
    old = previous['results']['contrast_stronger']['score']
    alternate = expanded['results']['enhanced_support']['score']
    if (old['matched'],alternate['matched'])!=(569,583):
        raise ValueError('两项已登记基线未复现')
    check = read(replay/'quiet/rows.json')
    if len(check)!=27:
        raise ValueError('历史宁静期筛查必须维持原27张')
    primal,card = load_model(package,device='cpu')
    del primal
    if card['id']!='AR-A0-s42' or card['weights_sha256']!=quiet['package_sha256']:
        raise ValueError('热启动权重和此前筛查不同')
    lut = origin['display_luts'][origin['arms'].index('contrast_stronger')]
    names = ('ar_weak_view_finetune.py','ar_boundary_finetune.py','ar_weak_contrast_replay.py',
             'fast_data.py','ar_bfloat16.py','ar_candidate_consensus.py','ar_seeded_extent.py','ar_scale_study.py')
    code = {name:digest(Path(__file__).with_name(name)) for name in names}
    protocol = {'code':code,'data':engine.data_identity(dataset),'warm_weights_sha256':card['weights_sha256'],
                'model_card_sha256':digest(package/'model.json'),'cohort_sha256':digest(cohort),
                'paired_baseline_sha256':digest(replay/'s42/summary.json'),'quiet_sha256':digest(replay/'quiet/summary.json'),
                'extent_reference_sha256':digest(extent/'summary.json'),'lut':lut,'arms':list(ARMS),
                'epochs':EPOCHS,'seed':SEED,'effective_batch':EFFECTIVE_BATCH,'learning_rate':LR,
                'loss':'same symmetric boundary-weighted BCE for both arms','inference':'frozen enhanced view, FP16, exact AR region metric',
                'augmentation':'weak-view arm only; each image alternates unchanged and weak contrast by index and epoch',
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('实验配置或输入身份改变，建立新编号')
    atomic_json(plan,protocol)
    train = CachedDataset(dataset,'AR','train',512,cache_root=cache)
    train.rows = cohort_rows(train,read(cohort))
    dev = CachedDataset(dataset,'AR','validation',512,cache_root=cache)
    quiet_data = SegmentationDataset(dataset,'AR','validation')
    if len(dev)!=276 or baseline.keys()!={r['uri'] for r in dev.rows}:
        raise ValueError('开发样本不一致')
    results = {}
    for arm in ARMS:
        folder = output/arm
        if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
            return progress(output,'paused',arm)
        config = {'id':f'AR-weak-contrast-{arm}-s{SEED}','category':'AR','model':'unet','size':512,'width':32,
                  'loss':'bce','ar_precision_policy':POLICY,'seed':SEED,'micro_batch':2,'effective_batch':EFFECTIVE_BATCH,
                  'min_epochs':EPOCHS,'max_epochs':EPOCHS,'experiment_sha256':digest(plan),'objective':arm}
        existing = read(folder/'development.json')
        if existing:
            if [existing[k] for k in ('checkpoint_sha256','rows_sha256','quiet_rows_sha256')]!=[
                    digest(folder/name) for name in ('last.pt','development-rows.json','quiet-rows.json')]:
                raise ValueError('已完成的检查点或逐图输出发生变化')
            results[arm] = existing
            continue
        state = read(folder/'status.json',{})
        if state.get('state')!='completed':
            progress(output,'training',arm)
            with training_adapter(train,dev,package,card,code,lut):
                state = engine.train(config,dataset,folder,resume=(folder/'last.pt').exists())
        if state.get('state')!='completed':
            return progress(output,state['state'],arm)
        progress(output,'evaluating',arm)
        results[arm] = evaluate(folder,dev,package,lut,baseline,check,quiet_data)
        append(ROOT/'out/training-20261112-v2','development','AR 弱对比配对训练完成一组',
               f'{arm} 完成 {results[arm]["actual_updates"]} 次更新，开发集匹配 {results[arm]["score"]["matched"]} 处。',
               run_id=config['id'],details={'report':str(folder/'development.json')})
    candidate,control = (results[name]['score'] for name in ('weak_view','warm_control'))
    result = {'state':'completed','results':results,'frozen_comparator':old,'other_comparator':alternate,
              'passes_vs_frozen':gate(old,candidate),'passes_vs_control':gate(control,candidate),
              'quiet_no_increase_vs_enhanced':results['weak_view']['quiet_candidate_images']<=quiet['enhanced_images_with_candidates'],
              'protocol_sha256':digest(plan),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    progress(output,'completed')
    return result


def progress(output,state,arm=None,**details):
    result = {'state':state,'arm':arm,'updated_utc':now(),**details}
    atomic_json(output/'progress.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','cohort','replay','extent','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--cache',type=Path,default=DEFAULT_CACHE)
    args = parser.parse_args()
    target = output_path(args.output,args.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            progress(target,'failed',error=str(error))
            raise
