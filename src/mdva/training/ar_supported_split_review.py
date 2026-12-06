"""Reproduce and visualize every AR match changed by the held split comparison."""

import argparse
from html import escape
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import binary_erosion, find_objects, label
import torch

from .ar_candidate_consensus_guard import masks_for
from .ar_fragment_candidate import native_candidates
from .ar_supported_instance_split import agree, check, marker_options, partition
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .runtime import Resources, configure_environment, digest, exclusive, output_path


def picture(gray, prior, parts, reference, roi):
    region = np.s_[max(0,roi[0].start-14):min(1024,roi[0].stop+14),max(0,roi[1].start-14):min(1024,roi[1].stop+14)]
    outline = (reference & ~binary_erosion(reference))[region]
    gray = np.repeat(gray[region][...,None],3,axis=2)
    colors = ((250,166,53),(106,179,255))
    apps = []
    for maps in ((prior,),parts):
        scene = gray.copy()
        for mask,c in zip(maps,colors):
            cut = mask[region]
            scene[cut] = (.6*scene[cut]+.4*np.asarray(c)).astype(np.uint8)
        scene[outline]=(82,237,151)
        apps.append(scene)
    gap = np.full((gray.shape[0],5,3),31,dtype=np.uint8)
    return Image.fromarray(np.concatenate((gray,gap,apps[0],gap,apps[1]),axis=1))


@torch.inference_mode()
def run(dataset, candidate, corpus, package, study):
    configure_environment()
    cv2.setNumThreads(1)
    result,plan,version = read(study/'summary.json'),read(study/'protocol.json'),read(candidate/'candidate.json')
    if (any(r['test_accessed'] for r in (result,plan,version)) or result['protocol_sha256']!=digest(study/'protocol.json')
            or result['hold_sha256']!=digest(study/'hold.json') or plan['candidate_sha256']!=digest(candidate/'candidate.json')
            or version['auxiliary_sha256']!=digest(candidate/'auxiliary.safetensors')
            or plan['mentor_sha256']!=digest(corpus/'summary.json')
            or read(corpus/'summary.json')['rows_sha256']['hold']!=digest(corpus/'hold.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只能读取同版本留出核查结果')
    data = SegmentationDataset(dataset,'AR','train')
    records = {r['uri']:r for r in data.rows}
    witnesses = {r['uri']:r for r in read(corpus/'hold.json')}
    base,card = load_model(package,device='cpu')
    aux,_ = load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('候选身份不符')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    out = []
    monitor = Resources()
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        for row in read(study/'hold.json'):
            diff = row['arms']['single_view']
            if not diff['gained'] and not diff['lost']:
                continue
            uri = row['uri']
            before, item = row['baseline'], records[uri]
            with Image.open(data.source(uri)) as im:
                gray = im.convert('L')
            ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
            native,_ = native_candidates(gray,base,aux,version['display_lut'],card['config']['size'],'cuda')
            views = masks_for(corpus,'hold',witnesses[uri])
            if check(native,views,ref,before,['single_view'])['single_view']!=diff:
                raise ValueError('旧错并逐图证据不能重新生成')
            by_component = find_objects(native)
            options = marker_options(native,views)
            observed = {}
            for change in diff['changes']:
                identity = change['candidate']
                roi = by_component[identity-1]
                parent = native[roi]==identity
                mask = partition(parent,agree(options[identity],1))
                split,_ = label(mask)
                parts = []
                for k in (1,2):
                    result_mask = np.zeros_like(native,dtype=bool)
                    result_mask[roi] = split==k
                    parts.append(result_mask)
                observed[identity] = roi,native==identity,parts
            for action in ('gained','lost'):
                for refid in diff[action]:
                    truth = ref==refid
                    identity = max(observed,key=lambda n:int((truth & observed[n][1]).sum()))
                    roi,original,parts = observed[identity]
                    area = int(truth.sum())
                    coverage = [float((truth & p).sum()/area) for p in (original,*parts)]
                    f=study/'images'/f'{len(out)+1:03}.png'
                    photo=picture(np.asarray(gray),original,parts,truth,roi)
                    commit(f,lambda stream:photo.save(stream,format='PNG'))
                    out.append({'uri':uri,'date':item['date'],'action':action,'reference':refid,'candidate':identity,
                                'reference_coverage_before':coverage[0],'reference_coverage_after':coverage[1:],
                                'asset':f.relative_to(study).as_posix(),'asset_sha256':digest(f)})
            monitor.sample()
    if len(out)!=sum(result['hold']['arms']['single_view'][k] for k in ('gained','lost')):
        raise ValueError('逐图变化核对不完整')
    page=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
          '<title>活动区拆分复算</title><style>body{max-width:1000px;margin:auto;padding:18px;font:16px/1.6 system-ui;color:#1c3342;background:#eef3f6}article{background:white;margin:12px 0;padding:14px}img{max-width:100%;height:auto}small{overflow-wrap:anywhere}</style>',
          '<h1>活动区拆分复算</h1><p>从左到右为原磁图、拆分前、拆分后。绿色描边是对应人工区域，橙色与蓝色分别标记拆分后的两块。覆盖率在原尺寸上计算。</p>']
    for r in out:
        title = '找回原漏检' if r['action']=='gained' else '丢失原匹配'
        large,small = sorted(r['reference_coverage_after'],reverse=True)
        page.append(f'<article><h2>{title} · {r["date"]} UTC</h2><p>覆盖人工区域从 {r["reference_coverage_before"]:.1%} 变为两个候选各覆盖 {large:.1%} 和 {small:.1%}。</p>'
                    f'<img src="{r["asset"]}" alt="原磁图和轮廓拆分前后"><small>{escape(r["uri"])}</small></article>')
    atomic_json(study/'examples.json',out)
    dest = study/'活动区拆分对照.html'
    commit(dest,lambda stream:stream.write(('\n'.join(page)+'</html>').encode('utf-8')))
    atomic_json(study/'examples-receipt.json',{'cases_sha256':digest(study/'examples.json'),'html_sha256':digest(dest),'test_accessed':False})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','candidate','corpus','package','study'):
        parser.add_argument('--'+key,type=Path,required=True)
    opts=parser.parse_args()
    opts.study = output_path(opts.study,opts.dataset)
    with exclusive(opts.study/'examples.lock'):
        run(**vars(opts))
