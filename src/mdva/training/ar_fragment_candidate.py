"""Freeze the first-seed AR research candidate and verify native-size mask export."""
import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file, save
from scipy.ndimage import label
import torch

from .ar_candidate_consensus import regions
from .ar_fragment_transfer import disjoint_fallback
from .ar_instance_guard import components, protect
from .ar_local_fragment_replay import bridges, combine
from .ar_protected_merge import RADIUS
from .ar_three_view_select import as_mask
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


@torch.inference_mode()
def native_candidates(image, primary, auxiliary, lut, size, device):
    if image.size!=(1024,1024):
        raise ValueError('目前只支持已核验的 1024×1024 HMI 显示域磁图')
    view = image.convert('L').point(lut)
    p,q = [predict(net,view,size,device) for net in (primary,auxiliary)]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    anchors,_ = protect(components(regions(p,kernel)),components(regions(q,kernel)),p,extra=True)
    original = as_mask(anchors)
    raster,edges = bridges(original,p,q,None)
    _,a = combine(raster,edges['prediction'],24,'prediction')
    _,b = combine(raster,edges['distance'],8,'distance')
    joins = disjoint_fallback(a,b)
    mask = original.copy()
    for entry in joins:
        yy,xx = np.asarray(entry['path']).T
        mask[yy,xx] = True
    ids,count = label(mask)
    if count!=int(raster.max())-len(joins) or count>65535:
        raise ValueError('连接改变了其他独立候选')
    return ids.astype(np.uint16),joins


def study(dataset,package,training,archive,trial,output):
    configure_environment()
    cv2.setNumThreads(1)
    selected = read(trial/'summary.json')
    plan = read(training/'protocol.json')
    proto = read(trial/'protocol.json')
    source = read(archive/'s42/protocol.json')
    report = read(training/'summary.json')
    checkpoint = training/'instance_coverage/last.pt'
    checkpoint_sha = digest(checkpoint)
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (selected,plan,source,report,proto))
            or selected['accepted']!=['with_short_fallback'] or selected['protocol_sha256']!=digest(trial/'protocol.json')
            or selected['development_sha256']!=digest(trial/'development.json')
            or report['protocol_sha256']!=digest(training/'protocol.json') or plan['seed']!=17
            or any(r['manifest_sha256']!=manifest for r in (source,plan,proto))
            or checkpoint_sha!=report['results']['instance_coverage']['development']['checkpoint_sha256']):
        raise ValueError('需要已冻结的种子17和同一开发队列')
    base,card = load_model(package,device='cpu')
    aux,_ = load_model(package,device='cpu')
    if card['weights_sha256']!=plan['weights_sha256'] or card['id']!='AR-A0-s42':
        raise ValueError('锚点模型包身份不同')
    aux_path = output/'auxiliary.safetensors'
    state = load_checkpoint(checkpoint)
    if state['identity']!=read(checkpoint.parent/'identity.json') or state['epoch']!=plan['epochs']:
        raise ValueError('微调终点身份变化')
    if not aux_path.exists():
        aux.load_state_dict(state['model'])
        tensors = {k:t.detach().cpu().contiguous() for k,t in aux.state_dict().items()}
        commit(aux_path,lambda f:f.write(save(tensors)))
        del tensors
    weights = load_file(str(aux_path),device='cpu')
    if weights.keys()!=state['model'].keys() or not all(
            torch.isfinite(t).all() and torch.equal(t,state['model'][k]) for k,t in weights.items()):
        raise ValueError('安全格式权重必须与原检查点逐项相等且有限')
    aux.load_state_dict(weights)
    del weights,state
    lut = source['display_luts'][source['arms'].index('contrast_stronger')]
    version = {'state':'frozen_research_candidate','auxiliary_seed':17,'anchor_id':card['id'],
               'anchor_sha256':card['weights_sha256'],'auxiliary_sha256':digest(aux_path),
               'checkpoint_sha256':checkpoint_sha,'source_sha256':digest(trial/'summary.json'),
               'data_sha256':manifest,'display_lut':lut,'input':'SSAFD registered HMI display JPG, 1024x1024',
               'code':{n:digest(Path(__file__).with_name(n)) for n in ('ar_fragment_candidate.py','ar_fragment_transfer.py',
                        'ar_instance_guard.py','ar_local_fragment_replay.py','ar_candidate_consensus.py','ar_weak_contrast_replay.py')},
               'test_accessed':False,'deployed':False}
    version_path = output/'candidate.json'
    if version_path.exists() and version!=read(version_path):
        raise ValueError('已有候选冻结记录的身份不同')
    atomic_json(version_path,version)
    expected = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(trial/'development.json')}
    data = SegmentationDataset(dataset,'AR','validation')
    if len(data)!=276 or set(expected)!={r['uri'] for r in data.rows}:
        raise ValueError('验收范围改变')
    rows = []
    version_sha = digest(version_path)
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux = base.cuda().eval(),aux.cuda().eval()
        for index,row in enumerate(data.rows,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已暂停导出核对')
            dest = output/'masks'/f'{index:03}.png'
            receipt = dest.with_suffix('.json')
            previous = read(receipt,{})
            if previous:
                if (previous['version_sha256']!=version_sha or previous['uri']!=row['uri']
                        or previous['mask_sha256']!=digest(dest)):
                    raise ValueError('导出记录已变化')
            else:
                with Image.open(data.source(row['uri'])) as image:
                    ids,joins = native_candidates(image,base,aux,lut,card['config']['size'],'cuda')
                commit(dest,lambda stream:Image.fromarray(ids).save(stream,format='PNG'))
                previous = {'uri':row['uri'],'date':row['date'],'asset':dest.relative_to(output).as_posix(),
                            'mask_sha256':digest(dest),'actions':len(joins),'version_sha256':version_sha}
            with Image.open(dest) as png:
                native = np.asarray(png)
            if (native.shape!=(1024,1024) or not np.array_equal(native,label(native>0)[0])
                    or pair_regions(native>0,np.load(data.source(row['mask_uri']),allow_pickle=False),'AR')!=expected[row['uri']]):
                raise ValueError('原生网格回读无法复现冻结的逐图结果')
            atomic_json(receipt,previous)
            rows.append(previous)
    atomic_json(output/'masks.json',rows)
    record = {'state':'completed','images':len(rows),'version_sha256':version_sha,'rows_sha256':digest(output/'masks.json'),
              'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',record)
    return record


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','package','training','archive','trial','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        print(study(**vars(args)),flush=True)
