"""Render the frozen developer review catalog without accepting or changing labels."""

import argparse
from collections import defaultdict
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import binary_erosion

from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .journal import read
from .runtime import digest, exclusive, output_path


GROUPS = {
    'verified_active_context':'磁场持续且有邻近通报',
    'persistent_unassigned':'有持续磁结构，身份待核对',
    'reference_boundary':'与参考轮廓重叠，核对边界',
    'model_agreement_only':'多个权重找到了相近范围',
    'insufficient_evidence':'观察证据不足',
}
REASONS = {
    'no_reference_overlap':'与公开标注无重叠',
    'fragment_of_missed_reference':'漏检区域的碎片',
    'covers_reference_but_overwide':'覆盖到参考区域但范围过宽',
    'overlaps_multiple_references':'跨多个参考区域',
    'both_coverage_tests_below_gate':'两个重叠条件均未达标',
    'fragment_of_matched_reference':'已匹配区域的额外碎片',
}


def illustration(gray, native, reference, candidate):
    y0,y1,x0,x1 = candidate['bbox']
    box = np.s_[max(0,y0-30):min(1024,y1+30),max(0,x0-30):min(1024,x1+30)]
    source = np.repeat(gray[box][...,None],3,axis=2)
    overlay = source.copy()
    target = native[box] == candidate['id']
    if target.sum() != candidate['area']:
        raise ValueError('待复核范围与已登记候选不同')
    neighbors = (native[box]>0) & ~target
    truth = reference[box]>0
    overlay[neighbors & ~binary_erosion(neighbors)] = (70,166,255)
    overlay[truth & ~binary_erosion(truth)] = (75,235,139)
    overlay[target] = (.57*overlay[target] + .43*np.array([255,150,32])).astype(np.uint8)
    overlay[target & ~binary_erosion(target)] = (255,166,53)
    separator = np.full((len(source),3,3),28,dtype=np.uint8)
    return Image.fromarray(np.concatenate((source,separator,overlay),axis=1))


def page(items, review):
    filters = ''.join(f'<option value="{key}">{text}</option>' for key,text in GROUPS.items())
    cards = []
    for row in items:
        evidence = row['observation'] or {}
        description = []
        if not evidence:
            description.append('此项用于核对原候选与公开轮廓的关系。')
        else:
            correlation = evidence['prior_field'].get('signed_correlation')
            if correlation is not None:
                description.append(f'两次磁图的有符号磁场相关系数 {correlation:.2f}。')
            else:
                description.append('缺少可量化的较早磁图比较。')
            nearby = evidence['nearby_prior_srs']
            if nearby:
                names = '、'.join(str(v['number']) for v in nearby)
                description.append(f'邻近通报短编号 {names}，关联待核对。')
        caption = ''.join(description)
        cards.append(f'<article data-group="{row["priority"]}" data-date="{escape(row["date"])}" hidden>'
                     f'<h2>{escape(row["date"])} UTC · 候选 {row["id"]}</h2>'
                     f'<p>{GROUPS[row["priority"]]} · {REASONS[row["category"]]} · '
                     f'相近轮廓 {row["independent_model_votes"]}/3 套权重</p>'
                     f'<img data-src="{row["asset"]}" alt="左侧原始磁图与右侧候选、参考轮廓对照" loading="lazy">'
                     f'<p>{escape(caption)}</p><small>{escape(row["uri"])}</small></article>')
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>活动区候选复核</title>
<style>
body{{max-width:1060px;margin:auto;padding:20px;font:16px/1.55 system-ui;background:#eef3f6;color:#192e3d}}
article{{background:#fff;border:1px solid #d3dfe4;padding:18px;margin:13px 0;border-radius:8px}}
img{{display:block;max-width:100%;max-height:340px;image-rendering:pixelated;width:auto;height:auto}}
h2{{font-size:1.12rem;margin:0}}small{{overflow-wrap:anywhere}}label{{display:inline-flex;align-items:center;gap:6px;margin:6px 12px 6px 0}}
input,select,button{{color:inherit;background:white;padding:7px;border:1px solid #9eb4bf;border-radius:4px;font:inherit;max-width:100%}}
nav{{display:flex;align-items:center;gap:10px;flex-wrap:wrap}}[hidden]{{display:none}}
</style>
<h1>活动区候选复核</h1>
<p>{review['images']} 张固定开发图上共有 {review['candidates']} 个未匹配候选。左侧是原磁图。右侧橙色为待核对候选，蓝色为同图其他候选，绿色为公开参考轮廓。磁场、通报和模型一致性都作为复核线索。</p>
<label>复核类型 <select id="group"><option value="">全部</option>{filters}</select></label>
<label>日期 <input id="date" type="date"></label>
<nav aria-label="分页"><button id="previous" type="button">上一页</button>
<output id="status" aria-live="polite"></output><button id="next" type="button">下一页</button></nav>
<main>{''.join(cards)}</main>
<script>
const entries = Array.from(document.querySelectorAll('article'));
const group = document.getElementById('group');
const date = document.getElementById('date');
const previous = document.getElementById('previous');
const next = document.getElementById('next');
const status = document.getElementById('status');
const perPage = 24;
let page = 0;
function show() {{
  const found = entries.filter(r => (!group.value || r.dataset.group === group.value)
      && (!date.value || r.dataset.date === date.value));
  const pages = Math.ceil(found.length / perPage);
  const chosen = new Set(found.slice(page * perPage, (page + 1) * perPage));
  for (const item of entries) {{
    item.hidden = !chosen.has(item);
    const image = item.querySelector('img');
    if (!item.hidden && !image.hasAttribute('src')) image.src = image.dataset.src;
  }}
  status.textContent = pages ? `共 ${{found.length}} 项 · 第 ${{page + 1}} / ${{pages}} 页` : '没有符合条件的候选';
  previous.disabled = page === 0;
  next.disabled = page + 1 >= pages;
}}
for (const filter of [group, date]) filter.addEventListener('change', () => {{ page = 0; show(); }});
previous.addEventListener('click', () => {{ page--; show(); }});
next.addEventListener('click', () => {{ page++; show(); }});
show();
</script></html>'''


def run(dataset, candidate, study):
    plan, report = read(study/'protocol.json'), read(study/'summary.json')
    receipt = read(candidate/'summary.json')
    if (any(r['test_accessed'] for r in (plan,report,receipt)) or report['state']!='completed'
            or report['protocol_sha256']!=digest(study/'protocol.json')
            or report['catalog_sha256']!=digest(study/'review-catalog.json')
            or plan['candidate_sha256']!=receipt['version_sha256']
            or plan['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json')):
        raise ValueError('复核图册只能使用已核验的开发候选')
    data = SegmentationDataset(dataset,'AR','validation')
    rows = {r['uri']:r for r in data.rows}
    catalog = defaultdict(list)
    for row in read(study/'review-catalog.json'):
        catalog[row['uri']].append(row)
    masks = {r['uri']:r for r in read(candidate/'masks.json')}
    items = []
    for uri, candidates in sorted(catalog.items()):
        mask = candidate/masks[uri]['asset']
        if digest(mask)!=masks[uri]['mask_sha256']:
            raise ValueError('复核候选掩膜身份改变')
        with Image.open(mask) as picture:
            native = np.asarray(picture)
        with Image.open(data.source(uri)) as picture:
            gray = np.asarray(picture.convert('L'))
        reference = np.load(data.source(rows[uri]['mask_uri']),allow_pickle=False)
        for item in candidates:
            name = f'images/{len(items)+1:03}.png'
            path = study/name
            figure = illustration(gray,native,reference,item)
            commit(path,lambda stream:figure.save(stream,format='PNG'))
            items.append({**item,'asset':name,'asset_sha256':digest(path)})
    items.sort(key=lambda row:(list(GROUPS).index(row['priority']),row['date'],row['uri'],row['id']))
    if len(items)!=report['review']['candidates']:
        raise ValueError('候选未全部进入图册')
    atomic_json(study/'gallery.json',items)
    html = study/'活动区候选复核.html'
    commit(html,lambda stream:stream.write(page(items,report['review']).encode('utf-8')))
    atomic_json(study/'gallery-receipt.json',{'catalog_sha256':report['catalog_sha256'],
        'assets_sha256':digest(study/'gallery.json'),'html_sha256':digest(html),'items':len(items),'test_accessed':False})


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','study'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.study = output_path(args.study,args.dataset)
    with exclusive(args.study/'gallery.lock'):
        run(**vars(args))
