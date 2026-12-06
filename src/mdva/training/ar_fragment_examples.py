"""Show recovered and unresolved activity regions with the exported native mask."""
import argparse
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_small_extent_guard_review import draw,measure
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .journal import read
from .runtime import digest,output_path


REASONS = {'no_predicted_pixels':'完全没有预测像素','combined_coverage_under_75':'合计覆盖不足',
           'fragmented_across_candidates':'范围分散在多个候选','candidate_coverage_under_50':'候选圈得过宽'}


def run(dataset,trial,replay,candidate,residuals,output):
    score = read(trial/'summary.json')
    exported = read(candidate/'summary.json')
    geometry = read(replay/'summary.json')
    failure = read(residuals/'summary.json')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (score,exported,geometry,failure))
            or score['development_sha256']!=digest(trial/'development.json')
            or geometry['development_sha256']!=digest(replay/'development.json')
            or exported['rows_sha256']!=digest(candidate/'masks.json') or failure['rows_sha256']!=digest(residuals/'rows.json')
            or exported['version_sha256']!=failure['version_sha256']
            or read(candidate/'candidate.json')['data_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('示例必须来自冻结的开发候选')
    native = {r['uri']:r for r in read(candidate/'masks.json')}
    original = {r['uri']:r for r in read(replay/'development.json')}
    dev = SegmentationDataset(dataset,'AR','validation')
    index = {r['uri']:r for r in dev.rows}
    wanted = []
    for row in read(trial/'development.json'):
        wanted.extend((row['uri'],n,'本轮找回') for n in row['arms']['with_short_fallback']['gained'])
    wanted.extend((r['uri'],r['reference'],'早期短缝曾错并') for r in read(replay/'legacy-cases.json'))
    all_misses = [(r['uri'],m) for r in read(residuals/'rows.json') for m in r['misses']]
    for category,name in REASONS.items():
        # Median-area failure, tie broken by URI and reference, avoids selecting a spectacular outlier.
        cases = sorted((m['area'],uri,m['reference']) for uri,m in all_misses if m['category']==category)
        if cases:
            _,uri,identifier = cases[len(cases)//2]
            wanted.append((uri,identifier,name))
    figures = []
    for uri,identifier,reason in wanted:
        entry = native[uri]
        png = candidate/entry['asset']
        if entry['mask_sha256']!=digest(png):
            raise ValueError('原尺寸导出内容改变')
        with Image.open(png) as image:
            after = np.asarray(image)>0
        before = after
        cached = original[uri]
        if cached.get('geometry'):
            archive = replay/cached['geometry']
            if digest(archive)!=cached['geometry_sha256']:
                raise ValueError('合并前网格改变')
            with np.load(archive,allow_pickle=False) as arrays:
                before = np.unpackbits(arrays['base'],axis=1).astype(bool)
        truth = np.load(dev.source(index[uri]['mask_uri']),allow_pickle=False)==identifier
        location = output/'images'/f'{len(figures)+1:03}.png'
        with Image.open(dev.source(uri)) as image:
            draw(image.convert('L'),truth,before,after,location)
        metrics = measure(after,truth)
        figures.append({'uri':uri,'reference':identifier,'date':index[uri]['date'],'reason':reason,'area':int(truth.sum()),
                        'best_overlap':metrics[0] if metrics else None,'asset':location.relative_to(output).as_posix(),
                        'asset_sha256':digest(location)})
    page = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>活动区自动标注验收</title>',
            '<style>body{font:17px/1.6 system-ui;margin:auto;max-width:980px;padding:20px;color:#162938;background:#f2f5f6}article{background:white;border:1px solid #d3dde0;padding:18px;margin:16px 0}img{display:block;max-width:100%;height:auto;margin:12px 0}small{overflow-wrap:anywhere}</style>',
            '<h1>活动区自动标注验收</h1><p>左图是原始磁图和人工区域的外框，中、右图分别是本轮合并前和合并后。绿色表示人工参考，橙色表示模型。下方保留本轮找回的全部区域、早期五处错并和四类剩余漏检各一个面积居中的案例。</p>']
    for row in figures:
        overlap = row['best_overlap']
        detail = (f"覆盖人工范围 {overlap['reference_coverage']:.1%}，候选落入人工范围 {overlap['candidate_coverage']:.1%}。"
                  if overlap else '没有候选与此处人工范围重合。')
        page.append(f"<article><h2>{row['reason']} · {row['date']} UTC · 图内区域 {row['reference']}</h2>"
                    f"<p>人工区域 {row['area']} 像素。{detail}</p><img src='{row['asset']}' alt='原始磁图、合并前、合并后'>"
                    f"<small>{escape(row['uri'])}</small></article>")
    page.append('</html>')
    atomic_json(output/'cases.json',figures)
    commit(output/'活动区识别验收图册.html',lambda stream:stream.write('\n'.join(page).encode('utf-8')))
    return len(figures)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','trial','replay','candidate','residuals','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
