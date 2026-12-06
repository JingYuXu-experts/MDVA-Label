"""Summarize the frozen AR weak-contrast comparison across three checkpoints."""

from __future__ import annotations

import argparse
from pathlib import Path

from .ar_candidate_consensus import MODELS
from .ar_grouped_data_report import paired
from .ar_protected_merge import matched_ids
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest, now


def run(study, extent, replication):
    strongest = 'contrast_stronger'
    comparisons, support, receipts = {}, {}, {}
    locked = {identifier:{} for identifier in MODELS}
    reference_days = set()
    for index, identifier in enumerate(MODELS):
        folder = study/identifier.rsplit('-',1)[-1]
        summary = read(folder/'summary.json')
        protocol = read(folder/'protocol.json')
        if summary['state']!='completed' or summary['test_accessed'] or summary['deployed'] or summary['run_id']!=identifier:
            raise ValueError('只归档身份一致的开发结果')
        sources = [folder/'protocol.json',folder/'rows.json']
        if [digest(path) for path in sources]!=[summary['protocol_sha256'],summary['rows_sha256']]:
            raise ValueError('对照证据身份改变')
        lut = protocol['display_luts'][protocol['arms'].index(strongest)]
        if index==0:
            frozen_lut = lut
        if lut!=frozen_lut:
            raise ValueError('三个权重必须用同一灰度映射')
        baseline = extent/'rows.json' if index==0 else replication/(identifier+'.json')
        if digest(baseline)!=protocol['baseline_sha256']:
            raise ValueError('对照基线身份改变')
        rows = read(folder/'rows.json')
        current = [{'uri':r['uri'],'date':r['date'],'score':r['arms'][strongest]['score']} for r in rows]
        prior = [{'uri':r['uri'],'date':r['date'],'score':r['with_extent'] if index else r['thresholds']['0.4']['score']}
                 for r in read(baseline)]
        if totals([r['score'] for r in current])!=summary['results'][strongest]['score']:
            raise ValueError('逐图证据与报告分数不同')
        pair = paired(prior,current)
        details = pair.pop('images')
        locked[identifier] = {'baseline':summary['baseline'], 'enhanced':summary['results'][strongest], 'paired':pair}
        comparisons[identifier] = details
        receipts[identifier] = digest(folder/'summary.json')
        for before in prior:
            support.setdefault(before['uri'],set()).update(matched_ids(before['score']))
        for row in current:
            support[row['uri']].update(matched_ids(row['score']))
            reference_days.add(row['date'])
    atomic_json(study/'paired-rows.json',comparisons)
    result = {'state':'completed','reports_sha256':receipts,'results':locked,'observed_days':len(reference_days),
              'all_pass_development_gate':all(r['enhanced']['passes_gate'] for r in locked.values()),
              'oracle_union_matched':sum(len(values) for values in support.values()),
              'oracle_note':'Uses reference IDs to pick compatible matches in each view; unattainable as a direct scored prediction.',
              'paired_rows_sha256':digest(study/'paired-rows.json'),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(study/'paired-closeout.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('study','extent','replication'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
