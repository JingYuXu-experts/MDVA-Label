"""Render every accepted additional AR pair from frozen development results."""

import argparse
from collections import Counter
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image

from .ar_fragment_residuals import overlap_table
from .ar_island_identity import evaluate_groups, identity_map
from .ar_island_pairing_review import panel
from .ar_protected_candidate_audit import classify
from .ar_sharp_neighbor_joins import collect
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .journal import read
from .runtime import digest


def build(dataset, candidate, guarded, replay):
    summary = read(replay/'summary.json')
    decisions = read(replay/'development.json')
    original = read(candidate/'summary.json')
    guard = read(guarded/'summary.json')
    protocol = read(replay/'protocol.json')
    if (any(r['test_accessed'] for r in (summary, original, guard, protocol))
            or summary['state'] != 'completed'
            or summary['protocol_sha256'] != digest(replay/'protocol.json')
            or protocol['data_sha256'] != digest(dataset/'manifest-hashes.json')
            or protocol['candidate_sha256'] != original['version_sha256']
            or protocol['older_dev_sha256'] != digest(guarded/'summary.json')
            or original['rows_sha256'] != digest(candidate/'masks.json')
            or guard['rows_sha256'] != digest(guarded/'rows.json')
            or collect(decisions) != summary['development']):
        raise ValueError('图册输入未通过冻结版本核验')

    data = SegmentationDataset(dataset, 'AR', 'validation')
    images = {r['uri']: r for r in data.rows}
    masks = {r['uri']: r for r in read(candidate/'masks.json')}
    older = {r['uri']: r for r in read(guarded/'rows.json')}
    examples = []
    residuals = []
    miss_types, unmatched_types = Counter(), Counter()
    for row in decisions:
        uri = row['uri']
        entry = masks[uri]
        asset = candidate/entry['asset']
        if digest(asset) != entry['mask_sha256']:
            raise ValueError('冻结候选掩膜发生变化')
        with Image.open(asset) as source:
            before = np.asarray(source)
        reference = np.load(data.source(images[uri]['mask_uri']), allow_pickle=False)
        prior = older[uri]['accepted']
        table = overlap_table(before, reference, row['original'])
        if (evaluate_groups(table, prior) != row['guarded']
                or evaluate_groups(table, [*prior, *row['added']]) != row['score']):
            raise ValueError('归组前后评分未能复现')
        after = identity_map(int(before.max()), [*prior, *row['added']])[before]
        if not np.array_equal(before > 0, after > 0):
            raise ValueError('归组改变了像素范围')
        unmatched, misses = classify(overlap_table(after, reference, row['score']))
        miss_types.update(r['category'] for r in misses)
        unmatched_types.update(r['category'] for r in unmatched)
        residuals.append({'uri':uri, 'misses':misses, 'unmatched':unmatched})
        matches = {r['candidate']: r for r in row['score']['matching_regions']}
        for pair in row['added']:
            added_id = int(after[before == pair[0]][0])
            match = matches.get(added_id)
            merged = after == added_id
            truth = reference == match['reference'] if match else (reference > 0) & merged
            track = next(link for link in row['links'][str(pair[0])] if link['candidate_fraction'] >= .5)
            destination = replay/'images'/f'{len(examples) + 1:03}.png'
            with Image.open(data.source(uri)) as image:
                preview = panel(image, truth, before, after, pair)
                commit(destination, lambda stream: preview.save(stream, format='PNG'))
            examples.append({'uri':uri, 'date':images[uri]['date'], 'pair':pair, 'track':track,
                             'match':match, 'recovered':bool(match and match['reference'] in row['gained']),
                             'asset':destination.relative_to(replay).as_posix(),
                             'asset_sha256':digest(destination)})
    if (len(examples) != summary['development']['joins']
            or sum(r['recovered'] for r in examples) != summary['development']['gained']):
        raise ValueError('案例图册未覆盖全部补充归组及找回区域')
    score = summary['development']['result']
    if (sum(miss_types.values()) != score['unmatched_references']
            or sum(unmatched_types.values()) != score['unmatched']):
        raise ValueError('剩余漏检和未匹配候选无法逐图复现')
    atomic_json(replay/'residuals.json', {'development_sha256':digest(replay/'development.json'),
                                         'miss_types':dict(miss_types),
                                         'unmatched_types':dict(unmatched_types), 'rows':residuals})
    examples.sort(key=lambda r: (not r['recovered'], r['date'], r['pair']))
    atomic_json(replay/'examples.json', examples)
    page = [
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
        '<title>活动区补充归组案例</title><style>body{max-width:1000px;margin:2rem auto;padding:0 1rem;font:16px/1.6 system-ui;color:#152a40}img{width:100%;height:auto}article{border-top:1px solid #b2c5d6}small{overflow-wrap:anywhere}</style>',
        '<h1>活动区补充归组案例</h1><p>每行从左到右是原磁图、参考范围（绿）、分开的候选（橙、紫）、归组后的候选（橙）。无匹配时，绿色仅显示与候选重叠的参考像素。归组只改变编号，候选的像素范围保持原样。</p>',
        f"<p>固定开发集共 {len(examples)} 对补充归组，找回 {summary['development']['gained']} 处，丢失 {summary['development']['lost']} 处。SHARP 为事后归档的观测产品。</p>",
    ]
    for row in examples:
        label = '找回原漏检' if row['recovered'] else '归组后未增加匹配'
        match = row['match']
        fractions = (f"覆盖参考 {match['reference_coverage']:.1%}，候选落入参考 {match['candidate_coverage']:.1%}。"
                     if match else '归组后仍未达到区域匹配要求。')
        page.append(f"<article><h2>{label} · {escape(row['date'])} UTC</h2>"
                    f"<p>SHARP 跟踪编号 {int(row['track']['harp'])}。{fractions}</p>"
                    f"<img src='{row['asset']}' alt='原图、参考、归组前、归组后' loading='lazy'>"
                    f"<small>{escape(row['uri'])}</small></article>")
    document = replay/'活动区补充归组对照.html'
    commit(document, lambda stream: stream.write(('\n'.join(page) + '</html>').encode('utf-8')))
    atomic_json(replay/'examples-receipt.json', {'html_sha256':digest(document),
                                                'cases_sha256':digest(replay/'examples.json'),
                                                'development_sha256':digest(replay/'development.json')})
    return len(examples)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset', 'candidate', 'guarded', 'replay'):
        parser.add_argument('--'+key, required=True, type=Path)
    print(build(**vars(parser.parse_args())), flush=True)
