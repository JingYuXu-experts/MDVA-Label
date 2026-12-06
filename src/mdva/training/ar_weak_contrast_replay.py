"""Replay a fixed weak-contrast remap with the archived AR checkpoint."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, find_objects, label
import torch

from .ar_candidate_consensus import MODELS, probability, regions
from .ar_protected_merge import RADIUS, gate, matched_ids
from .datasets import SegmentationDataset
from .diagnose import load_model
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ROOT = Path(__file__).resolve().parents[3]
GAINS = (1.5, 2.)
NAMES = ('contrast', 'contrast_stronger', 'supported_addition')


def remap_table(gain):
    """Symmetric display-domain remap with fixed neutral point and unchanged tails."""
    magnitude = np.arange(128,256,dtype=float)-127.5
    mapped = np.interp(magnitude,[0,8,24,127.5],[0,8*gain,24,127.5])
    high = np.round(127.5+mapped).astype(np.uint8)
    return np.concatenate((255-high[::-1],high)).tolist()


def supported_addition(original, modest, stronger):
    labels,_ = label(modest)
    result = original.copy()
    neighbors = binary_dilation(original)
    for i,bounds in enumerate(find_objects(labels),1):
        component = labels[bounds]==i
        if not np.any(neighbors[bounds] & component) and np.mean(stronger[bounds][component])>=.75:
            result[bounds] |= component
    return result


def predict(model, image, size, device):
    pixels = np.asarray(image.resize((size,size),Image.Resampling.BILINEAR),dtype=np.float32)/255.
    with torch.autocast(device, dtype=torch.float16, enabled=device=='cuda'):
        logits = model(torch.from_numpy(pixels[None,None]).to(device))
    if not torch.isfinite(logits).all():
        raise ValueError('对照推理存在非有限输出')
    return torch.nn.functional.interpolate(logits.float().sigmoid(),(1024,1024),mode='bilinear',align_corners=False)[0,0].cpu().numpy()


def run(dataset, experiment, diagnostic, extent, field, joint, output, run_id=MODELS[0]):
    configure_environment()
    cv2.setNumThreads(1)
    if not torch.cuda.is_available():
        raise ValueError('需复用既有 GPU 推理精度对照')
    output = output_path(output,dataset)
    reports = [read(folder/'summary.json') for folder in (extent,field,joint)]
    primary = run_id==MODELS[0]
    baseline_path = extent/('rows.json' if primary else run_id+'.json')
    baseline_sha = reports[0]['rows_sha256'] if primary else reports[0]['results'][run_id]['rows_sha256']
    sources = [(baseline_sha,baseline_path), (reports[1]['rows_sha256'],field/'rows.json'),
               (reports[2]['rows_sha256'],joint/'rows.json')]
    if any(r['test_accessed'] for r in reports) or any(sha!=digest(path) for sha,path in sources):
        raise ValueError('只允许读取已核验的旧开发资料')
    identity = read(diagnostic/'identity.json')
    identifier = run_id
    checkpoint = next(r['checkpoint_sha256'] for r in identity['checkpoints'] if r['id']==identifier)
    if digest(run_folder(experiment,identifier)/'best.pt')!=checkpoint:
        raise ValueError('检查点与开发概率身份不符')
    archived = {r['uri']:r for r in read(diagnostic/'case-index.json')
                if r['run_id']==identifier and r['split']==r['diagnostic_subset']=='validation'}
    data = SegmentationDataset(dataset,'AR','validation')
    expected = {r['uri']:r['thresholds']['0.4']['score'] if primary else r['with_extent'] for r in read(baseline_path)}
    zero = {(r['uri'],r['reference_id']) for r in read(joint/'rows.json') if r['reason']=='no_overlap'}
    if identity['test_accessed'] or len(data)!=276 or data.rows[0]['width']!=1024 or len(zero)!=56 or not archived.keys()==expected.keys()=={r['uri'] for r in data.rows}:
        raise ValueError('开发资料未按冻结清单配对')
    names = NAMES if primary else ('contrast_stronger',)
    tables = [remap_table(gain) for gain in (GAINS if primary else (GAINS[1],))]
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':digest(dataset/'manifest-hashes.json'),
                'diagnostic_index_sha256':digest(diagnostic/'case-index.json'),'baseline_sha256':baseline_sha,
                'field_sha256':reports[1]['rows_sha256'],'zero_overlap_sha256':reports[2]['rows_sha256'],
                'checkpoint_sha256':checkpoint,'run_id':identifier,'display_luts':tables,'arms':list(names),
                'policy':'Use old data only. Preserve 127.5 midpoint and tails; fixed gains. No reference in model or proposal inputs.',
                'test_accessed':False,'deployed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=protocol:
        raise ValueError('对照身份已改变，另建版本')
    finished = read(output/'summary.json')
    if finished and finished['protocol_sha256']==digest(plan) and finished['rows_sha256']==digest(output/'rows.json'):
        return finished
    atomic_json(plan,protocol)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    rows = []
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.75)
        model,configuration,saved = load_model(experiment,identifier,dataset)
        del saved
        size = configuration['config']['size']
        resource = Resources('cuda')
        for i,item in enumerate(data.rows,1):
            uri = item['uri']
            before = expected[uri]
            p = probability(diagnostic,archived[uri],checkpoint,item['mask_uri'])
            original = regions(p,kernel)
            reference = np.load(data.source(item['mask_uri']),allow_pickle=False)
            if pair_regions(original,reference,'AR')!=before:
                raise ValueError('冻结范围补全基线复算失败')
            with Image.open(data.source(uri)) as file:
                gray = file.convert('L')
            if i==1:
                replay = predict(model,gray,size,'cuda')
                if not np.allclose(replay,p,atol=1e-6,rtol=0):
                    raise ValueError('同一未变换灰度的推理未复现')
            masks = [regions(predict(model,gray.point(table),size,'cuda'),kernel) for table in tables]
            if primary:
                masks.append(supported_addition(original,*masks))
            scores = {}
            for name,mask in zip(names,masks,strict=True):
                score = pair_regions(mask,reference,'AR')
                gains = matched_ids(score)-matched_ids(before)
                scores[name] = {'score':score,'gained':sorted(gains),'lost':sorted(matched_ids(before)-matched_ids(score)),
                                'recovered_no_overlap':sorted(ref for ref in gains if (uri,ref) in zero)}
            rows.append({'uri':uri,'date':item['date'],'arms':scores})
            if i%16==0 or i==len(data):
                usage = resource.sample()
                atomic_json(output/'progress.json',{'state':'evaluating','evaluated':i,'total':len(data),'updated_utc':now()})
    baseline = totals(list(expected.values()))
    result = {}
    for name in names:
        arm = [r['arms'][name] for r in rows]
        score = totals([r['score'] for r in arm])
        result[name] = {'score':score,'passes_gate':gate(baseline,score),
                        **{key:sum(len(r[key]) for r in arm) for key in ('gained','lost','recovered_no_overlap')}}
    atomic_json(output/'rows.json',rows)
    summary = {'state':'completed','run_id':identifier,'images':len(rows),'baseline':baseline,'results':result,'resource':usage,
               'protocol_sha256':digest(plan),'rows_sha256':digest(output/'rows.json'),
               'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','evaluated':len(rows),'total':len(data),'updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','experiment','diagnostic','extent','field','joint','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--run-id',choices=MODELS,default=MODELS[0])
    args = parser.parse_args()
    output = output_path(args.output,args.dataset)
    with exclusive(output/'study.lock'):
        try:
            print(run(**vars(args)),flush=True)
        except Exception as error:
            atomic_json(output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
