"""Show every reference gained or lost by the supervised AR grouping replay."""
import argparse
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_fragment_residuals import overlap_table
from .ar_island_identity import evaluate_groups,identity_map
from .ar_protected_merge import matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .journal import read
from .runtime import digest,output_path


def panel(image,truth,before,after,target):
    touched=np.nonzero(truth|np.isin(before,target))
    bounds=[(max(0,int(axis.min())-20),min(size,int(axis.max())+21))
            for axis,size in zip(touched,truth.shape,strict=True)]
    (y0,y1),(x0,x1)=bounds
    window=np.s_[y0:y1,x0:x1]
    gray=np.asarray(image.convert('RGB').crop((x0,y0,x1,y1)))
    a,b=target
    columns=[]
    for sets in [[],[(truth,(50,210,130))],[(before==a,(255,170,49)),(before==b,(152,132,247))],
                 [(after==after[before==a][0],(255,170,49))]]:
        pixels=gray.copy()
        for mask,color in sets:
            cut=mask[window]
            pixels[cut]=.45*gray[cut]+.55*np.asarray(color)
        columns.append(pixels)
    return Image.fromarray(np.concatenate(columns,axis=1))


def run(dataset,candidate,transfer,replay,output):
    name='recover_only'
    result=read(replay/'summary.json')
    expected=result['arms'][name]['development']
    receipt=read(candidate/'summary.json')
    baseline=read(transfer/'summary.json')
    if (any(r['test_accessed'] for r in (result,receipt,baseline))
            or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or baseline['development_sha256']!=digest(transfer/'development.json')
            or result['protocol_sha256']!=digest(replay/'protocol.json')):
        raise ValueError('冻结的逐图候选无法核验')
    images=SegmentationDataset(dataset,'AR','validation')
    by_uri={r['uri']:r for r in images.rows}
    masks={r['uri']:r for r in read(candidate/'masks.json')}
    original={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'development.json')}
    examples=[]
    for decision in read(replay/(name+'-development.json')):
        if not (decision['gained'] or decision['lost']):
            continue
        uri=decision['uri']
        entry=masks[uri]
        path=candidate/entry['asset']
        if digest(path)!=entry['mask_sha256']:
            raise ValueError('猜测归组前的原始掩膜摘要不同')
        with Image.open(path) as image:
            before=np.asarray(image)
        native=np.load(images.source(by_uri[uri]['mask_uri']),allow_pickle=False)
        table=overlap_table(before,native,original[uri])
        score=evaluate_groups(table,decision['pairs'])
        if score!=decision['score']:
            raise ValueError('归组后评价不能复现')
        after=identity_map(int(before.max()),decision['pairs'])[before]
        if not np.array_equal(before>0,after>0):
            raise ValueError('归组不能改变范围像素')
        old={r['reference']:r for r in original[uri]['matching_regions']}
        new={r['reference']:r for r in score['matching_regions']}
        for outcome,ids in [('gained',sorted(matched_ids(score)-old.keys())),
                            ('lost',sorted(old.keys()-matched_ids(score)))]:
            for identifier in ids:
                new_id=new[identifier]['candidate'] if outcome=='gained' else None
                pair=next(p for p in decision['pairs'] if
                          (after[before==p[0]][0]==new_id if new_id else old[identifier]['candidate'] in p))
                ref=native==identifier
                merged=after==after[before==pair[0]][0]
                hits=int(np.count_nonzero(merged&ref))
                asset=output/'images'/f'{len(examples)+1:03}.png'
                with Image.open(images.source(uri)) as image:
                    frame=panel(image,ref,before,after,pair)
                commit(asset,lambda file:frame.save(file,format='PNG'))
                examples.append({'uri':uri,'date':by_uri[uri]['date'],'reference':identifier,'outcome':outcome,
                    'pieces':pair,'before_match':old.get(identifier),'after_reference_coverage':hits/int(ref.sum()),
                    'after_candidate_coverage':hits/int(merged.sum()),'asset':asset.relative_to(output).as_posix(),
                    'asset_sha256':digest(asset)})
    for key in ('lost','gained'):
        if sum(r['outcome']==key for r in examples)!=expected[key]:
            raise ValueError('真实对照遗漏')
    examples.sort(key=lambda r:(r['outcome']!='lost',r['date'],r['reference']))
    atomic_json(output/'cases.json',examples)
    lines=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
           '<title>活动区图块归组对照</title><style>body{max-width:980px;margin:2rem auto;padding:0 1rem;font:16px/1.65 system-ui;color:#173049}img{max-width:100%;height:auto}article{border-top:1px solid #a8bcca}small{overflow-wrap:anywhere}</style>',
           '<h1>活动区图块归组对照</h1><p>每行依次为原磁图、人工范围（绿）、归组前（橙和紫表示两个候选）、归组后（同为橙色）。归组只改区域编号。全部受到影响的人工区域如下，先列错并。</p>']
    for row in examples:
        label='失去原匹配' if row['outcome']=='lost' else '找回原漏检'
        lines.append(f"<article><h2>{label} · {row['date']} UTC · 区域 {row['reference']}</h2>"
                     f"<p>归组后覆盖人工区域 {row['after_reference_coverage']:.1%}，候选落入人工区域 {row['after_candidate_coverage']:.1%}。</p>"
                     f"<img src='{row['asset']}' alt='原图、参考、归组前、归组后'><br><small>{escape(row['uri'])}</small></article>")
    commit(output/'活动区图块归组对照.html',lambda file:file.write(('\n'.join(lines)+'</html>').encode('utf-8')))
    return len(examples)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','replay','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
