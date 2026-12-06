"""Compare the best-Dice and last checkpoints on held-out training images only."""
import argparse
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import torch

from .ar_fragment_candidate import native_candidates
from .ar_protected_merge import matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions,totals
from .runtime import configure_environment,digest,exclusive,output_path
from .train import load_checkpoint


def summary(rows):
    return {'score':totals([r['score'] for r in rows]),
            'gained':sum(len(r['gained']) for r in rows),
            'lost':sum(len(r['lost']) for r in rows)}


def run(dataset,package,candidate,transfer,training,output):
    configure_environment()
    cv2.setNumThreads(1)
    study,plan=read(training/'summary.json'),read(training/'protocol.json')
    version,receipt=read(candidate/'candidate.json'),read(candidate/'summary.json')
    prior=read(transfer/'summary.json')
    last_rows=read(training/'hold.json')
    if (any(r['test_accessed'] for r in (study,plan,version,receipt,prior))
            or study['protocol_sha256']!=digest(training/'protocol.json')
            or study['results']['hold']['rows_sha256']!=digest(training/'hold.json')
            or plan['baseline_sha256']!=digest(transfer/'summary.json')
            or plan['native_candidate_sha256']!=digest(candidate/'candidate.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('检查点核对需使用同一训练留出与冻结候选')
    folder=training/'pieces'
    best=load_checkpoint(folder/'best.pt')
    if best['identity']!=read(folder/'identity.json') or best['epoch']!=read(folder/'status.json')['best_epoch']:
        raise ValueError('最佳 Dice 权重编号不同')
    base,card=load_model(package,device='cpu')
    aux,_=load_model(package,device='cpu')
    if card['weights_sha256']!=version['anchor_sha256']:
        raise ValueError('锚点权重变化')
    aux.load_state_dict(best['model'])
    epoch=best['epoch']
    del best
    base_scores={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'hold.json')}
    base_totals=totals(list(base_scores.values()))
    if len(base_scores)!=96 or base_scores.keys()!={r['uri'] for r in last_rows} or base_totals!=study['results']['hold']['baseline']:
        raise ValueError('96张留出不一致')
    pool=SegmentationDataset(dataset,'AR','train')
    sources={r['uri']:r for r in pool.rows}
    rows=[]
    with exclusive(ROOT/'.mdva/training-gpu.lock'),torch.inference_mode():
        torch.cuda.set_per_process_memory_fraction(.73)
        base,aux=base.cuda().eval(),aux.cuda().eval()
        for uri,original in base_scores.items():
            with Image.open(pool.source(uri)) as image:
                native,_=native_candidates(image,base,aux,version['display_lut'],card['config']['size'],'cuda')
            ref=np.load(pool.source(sources[uri]['mask_uri']),allow_pickle=False)
            score=pair_regions(native>0,ref,'AR')
            a,b=matched_ids(original),matched_ids(score)
            rows.append({'uri':uri,'score':score,'gained':sorted(b-a),'lost':sorted(a-b)})
    earliest={(r['uri'],n) for r in rows for n in r['gained']}
    latest={(r['uri'],n) for r in last_rows for n in r['gained']}
    atomic_json(output/'best-hold.json',rows)
    result={'state':'completed','baseline':base_totals,'best_dice_epoch':epoch,'best_dice_on_hold':summary(rows),
            'last_epoch':read(folder/'status.json')['completed_epoch'],'last_on_hold':summary(last_rows),
            'shared_recoveries':len(earliest&latest),'split':'training_hold_only','test_accessed':False,'deployed':False,
            'observational_check_only':True,'source_sha256':digest(training/'summary.json'),
            'rows_sha256':digest(output/'best-hold.json')}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','package','candidate','transfer','training','output'):
        parser.add_argument('--'+key,type=Path,required=True)
    args=parser.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
