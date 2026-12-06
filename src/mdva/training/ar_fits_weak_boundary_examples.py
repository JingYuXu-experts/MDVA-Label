"""Reproduce a fixed set of boundary gains and losses from the paired FITS replay."""

import argparse
from html import escape
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import binary_erosion
import torch

from .ar_candidate_field_evidence import training_pool
from .ar_fragment_candidate import native_candidates
from .ar_small_extent_guard_review import measure
from .ar_training_coverage import validate_field
from .ar_unlabelled_core_probe import MODES, view
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import Resources, configure_environment, digest, exclusive, output_path


def comparison(images, masks, reference):
    rows, cols = np.where(reference)
    top, bottom = max(0,int(rows.min())-48),min(reference.shape[0],int(rows.max())+49)
    left, right = max(0,int(cols.min())-48),min(reference.shape[1],int(cols.max())+49)
    window = np.s_[top:bottom, left:right]
    rim = (reference & ~binary_erosion(reference))[window]
    width, height = right-left, bottom-top
    canvas = Image.new('RGB',(3*width+8,height),(20,32,43))
    for i,(image,mask) in enumerate(zip(images,masks,strict=True)):
        pixels = np.array(image.crop((left,top,right,bottom)).convert('RGB'))
        region = mask[window]
        pixels[region] = (.55*pixels[region]+.45*np.array([255,142,32])).astype(np.uint8)
        pixels[rim] = (57,238,149)
        canvas.paste(Image.fromarray(pixels),(i*(width+4),0))
    return canvas


def run(dataset, candidate, physical, package, study):
    configure_environment()
    cv2.setNumThreads(1)
    result = read(study/'summary.json')
    plan = read(study/'protocol.json')
    version = read(candidate/'candidate.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (result['state'] != 'completed' or any(r['test_accessed'] for r in (plan,result,version))
            or result['protocol_sha256'] != digest(study/'protocol.json')
            or plan['manifest_sha256'] != manifest or plan['candidate_sha256'] != digest(candidate/'candidate.json')
            or version['auxiliary_sha256'] != digest(candidate/'auxiliary.safetensors')
            or read(candidate/'summary.json')['rows_sha256'] != digest(candidate/'masks.json')):
        raise ValueError('案例需要已完成且指纹一致的配对诊断')
    pool, receipts = training_pool(physical,manifest)
    if receipts != plan['fields']:
        raise ValueError('实测磁场来源变化')
    dev = SegmentationDataset(dataset,'AR','validation')
    index = {r['uri']:r for r in dev.rows}
    native = {r['uri']:r for r in read(candidate/'masks.json')}
    groups = {'both_recover':[], 'linear_only':[], 'weak_only':[], 'limb_both_lost':[]}
    for row in read(study/'development.json'):
        if row['protocol_sha256'] != result['protocol_sha256'] or row['uri'] not in index:
            raise ValueError('配对诊断逐图记录变化')
        a,b = (row['arms'][k] for k in MODES)
        linear, weak = set(a['gained']), set(b['gained'])
        selection = {'both_recover':linear & weak, 'linear_only':linear-weak, 'weak_only':weak-linear,
                     'limb_both_lost':set(a['lost']) & set(b['lost']) & set(row['groups'].get('limb',[]))}
        for k,identities in selection.items():
            groups[k].extend((row['uri'],identifier,row) for identifier in sorted(identities))
    captions = {'both_recover':'两种实测映射均找回','linear_only':'仅线性映射找回',
                'weak_only':'仅弱场增强找回','limb_both_lost':'两种映射均漏掉原本找对的边缘区域'}
    base, card = load_model(package,device='cpu')
    aux, _ = load_model(package,device='cpu')
    if card['id'] != version['anchor_id'] or card['weights_sha256'] != version['anchor_sha256']:
        raise ValueError('研究模型身份变化')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    examples = []
    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>活动区完整轮廓 · 实测磁图对照</title>',
            '<style>body{font:16px/1.65 system-ui;color:#182e3c;background:#eff4f6;max-width:1024px;margin:auto;padding:1rem}article{background:white;padding:1rem;margin:1rem 0}img{display:block;width:100%;height:auto}small{overflow-wrap:anywhere}ol{display:grid;grid-template-columns:repeat(3,1fr);gap:.5rem;padding-left:1rem}h2{font-size:1.15rem}</style>',
            '<h1>活动区完整轮廓 · 实测磁图对照</h1><p>绿色边线是人工参考区域，橙色是模型预测。三幅图是同一位置、同一时间的局部。全尺寸评价要求候选覆盖参考至少 75%，且候选至少 50% 落在对应参考内。</p><p>每类按文件名和区域编号排序，展示序列中部的两项。完整统计见同目录的 summary.json。</p>']
    limits = Resources()
    with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        base, aux = base.cuda().eval(), aux.cuda().eval()
        for name,items in groups.items():
            items.sort(key=lambda r:(r[0],r[1]))
            start = max(0,len(items)//2-1)
            for uri,identifier,row in items[start:start+2]:
                if (study/'PAUSE').exists():
                    raise InterruptedError('已暂停案例核对')
                source = index[uri]
                reference = np.load(dev.source(source['mask_uri']),allow_pickle=False)
                truth = reference == identifier
                with Image.open(dev.source(uri)) as im:
                    original = im.convert('L')
                entry = native[uri]
                mask_path = candidate/entry['asset']
                record = pool['validation'][uri]
                if digest(mask_path) != entry['mask_sha256'] or record['array_sha256'] != row['field_sha256']:
                    raise ValueError('案例配准或原候选文件变化')
                with Image.open(mask_path) as im:
                    anchor = np.asarray(im)>0
                field = validate_field(record)
                rendered = [view(field,key) for key in MODES]
                panels = [anchor,*(native_candidates(im,base,aux,version['display_lut'],card['config']['size'],'cuda')[0]>0
                                   for im in rendered)]
                scores = [row['baseline'],*(row['arms'][key]['score'] for key in MODES)]
                if any(pair_regions(m,reference,'AR') != score for m,score in zip(panels,scores,strict=True)):
                    raise ValueError('案例推理未复现冻结逐图得分')
                png = study/'examples'/f'{len(examples)+1:02}.png'
                canvas = comparison([original,*rendered],panels,truth)
                commit(png,lambda stream:canvas.save(stream,format='PNG'))
                asset = png.relative_to(study).as_posix()
                values = []
                for mask, score in zip(panels,scores,strict=True):
                    matched = next((m for m in score['matching_regions'] if m['reference']==identifier),None)
                    best = measure(mask,truth)
                    vals = matched or (best[0] if best else None)
                    values.append({'matched':bool(matched),'coverage':vals['reference_coverage'] if vals else 0.,
                                   'purity':vals['candidate_coverage'] if vals else 0.})
                snippets = [f"<li>{label}<br>{'匹配' if sc['matched'] else '未匹配'}<br>覆盖 {sc['coverage']:.1%} · 候选内重叠 {sc['purity']:.1%}</li>"
                            for label,sc in zip(('源磁图','实测线性映射','实测弱场增强'),values,strict=True)]
                page.append(f"<article><h2>{captions[name]} · {escape(source['date'])} · 图内区域 {identifier}</h2>"
                            f"<ol>{''.join(snippets)}</ol><img src='{asset}' alt='三种输入及预测轮廓对照'>"
                            f"<small>{escape(uri)}</small></article>")
                examples.append({'group':name,'uri':uri,'reference':identifier,'asset':asset,'asset_sha256':digest(png),
                                 'measurements':values})
                limits.sample()
    commit(study/'实测磁场输入对照图册.html',lambda stream:stream.write(('\n'.join(page)+'</html>').encode('utf-8')))
    atomic_json(study/'examples.json',{'cases':examples,'cohorts':{k:len(v) for k,v in groups.items()},
                                     'protocol_sha256':result['protocol_sha256'],'test_accessed':False})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','physical','package','study'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.study = output_path(args.study,args.dataset)
    with exclusive(args.study/'study.lock'):
        run(**vars(args))
