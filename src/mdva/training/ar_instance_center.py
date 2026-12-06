"""Bounded AR center and extent pilot on the original train/development splits."""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation
import torch
from torch import nn
from torch.nn import functional as F

from .ar_candidate_consensus import MODELS
from .ar_protected_merge import gate, matched_ids
from .ar_three_view_select import as_mask, prepare
from .ar_weak_contrast_replay import remap_table
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .models import ConvBlock
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import atomic_checkpoint, load_checkpoint

SIZE, GRID, EPOCHS, BATCH, SEED = 1024, 128, 20, 8, 17
CELL = SIZE // GRID
SCORES = (.25, .35, .50, .65, .80)
FIXED_SCORE = .50
ROOT = Path(__file__).resolve().parents[3]


class Detector(nn.Module):
    def __init__(self):
        super().__init__()
        self.entry = nn.Sequential(nn.Conv2d(1, 16, 5, stride=2, padding=2), nn.ReLU(),
                                   nn.Conv2d(16, 24, 3, stride=2, padding=1), nn.ReLU())
        self.local = ConvBlock(24, 24)
        self.middle = ConvBlock(24, 48)
        self.coarse = ConvBlock(48, 64)
        self.refine = ConvBlock(24 + 48 + 64, 48)
        self.out = nn.Conv2d(48, 5, 1)
        with torch.no_grad():
            self.out.bias[0] = -2.19

    def forward(self, x):
        fine = self.local(self.entry(x))
        mid = self.middle(F.max_pool2d(fine, 2))
        coarse = self.coarse(F.max_pool2d(mid, 2))
        features = torch.cat([fine, F.interpolate(mid, (GRID, GRID), mode='bilinear', align_corners=False),
                              F.interpolate(coarse, (GRID, GRID), mode='bilinear', align_corners=False)], dim=1)
        return self.out(self.refine(features))


def targets(boxes):
    heat = np.zeros((GRID, GRID), dtype=np.float32)
    sizes = np.zeros((4, GRID, GRID), dtype=np.float32)
    for x0, y0, x1, y1 in boxes:
        width, height = x1-x0, y1-y0
        cx, cy = (x0+x1)/(2*CELL), (y0+y1)/(2*CELL)
        x, y = int(cx), int(cy)
        if min(x0, y0, width-1, height-1)<0 or max(x1, y1)>SIZE or heat[y, x]==1:
            raise ValueError('活动区盒越界或同一网格内出现两个中心')
        sigma_x, sigma_y = np.clip([width/(6*CELL), height/(6*CELL)], 1., 6.)
        yy, xx = np.ogrid[:GRID,:GRID]
        spread = np.exp(-.5*((xx-x)/sigma_x)**2-.5*((yy-y)/sigma_y)**2)
        np.maximum(heat, spread, out=heat)
        sizes[:, y, x] = np.log(width/CELL), np.log(height/CELL), cx-x, cy-y
    return np.concatenate((heat[None], sizes))


def objective(output, target):
    logits = output[:, 0].float()
    heat = target[:, 0]
    centers = heat == 1
    probability = logits.sigmoid()
    focal = torch.where(centers, (1-probability)**2, (1-heat)**4 * probability**2)
    classify = (F.binary_cross_entropy_with_logits(logits, centers.float(), reduction='none') * focal).sum()
    size = F.smooth_l1_loss(output[:, 1:].float(), target[:, 1:], reduction='none')
    return (classify + (size * centers[:,None]).sum()) / centers.sum().clamp(min=1)


def ellipse(cx, cy, width, height):
    x0, x1 = max(0, int(np.floor(cx-width/2))), min(SIZE, int(np.ceil(cx+width/2)))
    y0, y1 = max(0, int(np.floor(cy-height/2))), min(SIZE, int(np.ceil(cy+height/2)))
    if x1<=x0 or y1<=y0:
        return None
    yy, xx = np.ogrid[y0:y1,x0:x1]
    mask = ((xx+.5-cx)/(width/2))**2 + ((yy+.5-cy)/(height/2))**2 <= 1
    return ((slice(y0,y1),slice(x0,x1)),mask) if mask.any() else None


def proposals(output):
    logits = output[:,0].float()
    scores = logits.sigmoid()
    peaks = (logits==F.max_pool2d(logits, 3, stride=1, padding=1)) & (scores>=min(SCORES))
    locations = torch.nonzero(peaks[0], as_tuple=False)
    values = output[0,:,locations[:,0],locations[:,1]].float().T
    rows = []
    for (y,x), (score,logw,logh,dx,dy) in zip(locations.cpu().tolist(), values.cpu().tolist(), strict=True):
        width, height = np.exp(np.clip([logw,logh], np.log(.5), np.log(64))) * CELL
        coordinates = ((x+np.clip(dx,0.,1.))*CELL,(y+np.clip(dy,0.,1.))*CELL,float(width),float(height))
        shape = ellipse(*coordinates)
        if shape:
            rows.append((float(torch.sigmoid(torch.tensor(score))), shape, tuple(map(float, coordinates))))
    return sorted(rows, key=lambda r: -r[0])


def insert(base, rows, cutoff):
    result = base.copy()
    old_neighborhood = binary_dilation(base)
    accepted = []
    for score, (bounds, patch), geometry in rows:
        if score<cutoff:
            break
        if np.any(old_neighborhood[bounds]&patch):
            continue
        # Refresh the neighborhood only for accepted shapes, keeping every anchor distinct.
        result[bounds] |= patch
        y,x = bounds
        padded = (slice(max(0,y.start-1),min(SIZE,y.stop+1)),
                  slice(max(0,x.start-1),min(SIZE,x.stop+1)))
        grown = result[padded]
        old_neighborhood[padded] |= grown | binary_dilation(grown)
        accepted.append({'score':score,'ellipse':geometry})
    return result,accepted


def inputs(data, uri, size=512):
    with Image.open(data.source(uri)) as im:
        gray = im.convert('L').point(remap_table(2.)).resize((size,size),Image.Resampling.BILINEAR)
        return np.asarray(gray,dtype=np.uint8).copy()


def train(model, pictures, labels, output, protocol_sha):
    optimizer = torch.optim.AdamW(model.parameters(), lr=.001)
    checkpoint = output/'last.pt'
    history = []
    if checkpoint.exists():
        saved = load_checkpoint(checkpoint)
        if saved['protocol_sha256']!=protocol_sha:
            raise ValueError('检查点身份不符')
        model.load_state_dict(saved['model'])
        optimizer.load_state_dict(saved['optimizer'])
        history = saved['history']
    monitor = Resources()
    model.train()
    for epoch in range(len(history)+1,EPOCHS+1):
        if (output/'PAUSE').exists():
            return False
        order = np.random.default_rng(SEED+epoch).permutation(len(pictures))
        epoch_loss = 0.
        for step, ids in enumerate(np.array_split(order, len(order)//BATCH),1):
            x = torch.from_numpy(pictures[ids,None]).cuda().float()/255
            y = torch.from_numpy(labels[ids]).cuda()
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast('cuda', dtype=torch.bfloat16):
                output_tensor = model(x)
            loss = objective(output_tensor,y)
            loss.backward()
            norm = nn.utils.clip_grad_norm_(model.parameters(), 10., error_if_nonfinite=True)
            optimizer.step()
            epoch_loss += float(loss.detach())
            if step in (1, len(order)//BATCH):
                atomic_json(output/'progress.json', {'state':'training','epoch':epoch,'epochs':EPOCHS,
                    'batch':step,'batches':len(order)//BATCH,'gradient_norm':float(norm),
                    'resource':monitor.sample(),'updated_utc':now()})
        history.append({'epoch':epoch,'loss':epoch_loss/(len(order)//BATCH),'resource':monitor.sample()})
        atomic_checkpoint(checkpoint,{'protocol_sha256':protocol_sha,'model':model.state_dict(),
                                     'optimizer':optimizer.state_dict(),'history':history})
        atomic_json(output/'metrics.json',history)
    return True


@torch.inference_mode()
def evaluate(model, data, cohort, archive, part, cuts, output):
    records = {item['uri']:item for item in data.rows}
    rows = []
    model.eval()
    monitor = Resources()
    for i,item in enumerate(cohort,1):
        uri = item['uri']
        reference = np.load(data.source(records[uri]['mask_uri']),allow_pickle=False)
        shapes = prepare(archive/part/item['file'],item)
        base = as_mask([shape for shape in shapes if shape.view==0])
        before = item['scores'][MODELS[0]]
        if pair_regions(base, reference,'AR')!=before:
            raise ValueError('原对照形状无法复现')
        x = torch.from_numpy(inputs(data,uri)[None,None]).cuda().float()/255
        with torch.autocast('cuda',dtype=torch.bfloat16):
            prediction = model(x)
        if not torch.isfinite(prediction).all():
            raise ValueError('中心检测产生非有限输出')
        candidates = proposals(prediction)
        added = {}
        for cutoff in cuts:
            final,accepted = insert(base,candidates,cutoff)
            score = pair_regions(final,reference,'AR')
            prior, now_matched = matched_ids(before), matched_ids(score)
            if score['candidates']!=before['candidates']+len(accepted):
                raise ValueError('候选必须彼此独立')
            added[str(cutoff)] = {'score':score,'gained':sorted(now_matched-prior),'lost':sorted(prior-now_matched),
                                   'proposals':accepted}
        isolated, accepted = insert(np.zeros_like(base),candidates,FIXED_SCORE)
        rows.append({'uri':uri,'baseline':before,'added':added,
                     'standalone':pair_regions(isolated,reference,'AR'),'standalone_proposals':accepted})
        if i%16==0 or i==len(cohort):
            atomic_json(output/'progress.json',{'state':'evaluating','cohort':part,'images':i,
                'total':len(cohort),'resource':monitor.sample(),'updated_utc':now()})
    atomic_json(output/(part+'.json'), rows)
    return rows


def result(rows, cutoff):
    items = [row['added'][str(cutoff)] for row in rows]
    return {'score':totals([item['score'] for item in items]),
            'gained':sum(len(item['gained']) for item in items),'lost':sum(len(item['lost']) for item in items)}


def run(dataset, corpus, intake, output):
    cv2.setNumThreads(1)
    configure_environment()
    manifest = digest(dataset/'manifest-hashes.json')
    archived, boxes = read(corpus/'summary.json'),read(intake/'summary.json')
    if (archived['test_accessed'] or boxes['test_accessed'] or boxes['manifest_sha256']!=manifest
            or archived['protocol_sha256']!=digest(corpus/'protocol.json')
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest
            or boxes['sets']['fit']['rows_sha256']!=digest(intake/'fit.json')
            or any(digest(corpus/(k+'.json'))!=archived['rows_sha256'][k] for k in ('fit','hold','development'))):
        raise ValueError('实验输入指纹不符')
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'corpus_sha256':digest(corpus/'summary.json'),
                'intake_sha256':digest(intake/'summary.json'),'seed':SEED,'epochs':EPOCHS,'batch':BATCH,
                'grid':GRID,'hold_scores':SCORES,'diagnostic_score':FIXED_SCORE,'test_accessed':False}
    plan = output/'protocol.json'
    if plan.exists() and read(plan)!=dict(protocol,hold_scores=list(SCORES)):
        raise ValueError('模型或协议改变，另建实验版本')
    atomic_json(plan,protocol)
    train_data = SegmentationDataset(dataset,'AR','train')
    dev_data = SegmentationDataset(dataset,'AR','validation')
    train_uris, dev_uris = ({row['uri'] for row in data.rows} for data in (train_data,dev_data))
    fit,hold,dev = (read(corpus/(name+'.json')) for name in ('fit','hold','development'))
    fit_uris,hold_uris,cohort_dev = ({row['uri'] for row in group} for group in (fit,hold,dev))
    if (len(fit_uris)!=288 or len(hold_uris)!=96 or len(cohort_dev)!=276 or cohort_dev!=dev_uris
            or not fit_uris|hold_uris <= train_uris or fit_uris&hold_uris or train_uris&dev_uris):
        raise ValueError('只能使用已登记的训练拟合、留出和开发集')
    instance = defaultdict(list)
    for row in read(intake/'fit.json'):
        instance[row['uri']].append(row['bbox_xyxy'])
    if not instance.keys()<=fit_uris:
        raise ValueError('训练框超出拟合集')
    pictures = np.stack([inputs(train_data,row['uri']) for row in fit])
    labels = np.stack([targets(instance[row['uri']]) for row in fit])
    torch.manual_seed(SEED)
    torch.cuda.set_per_process_memory_fraction(.73)
    model = Detector().cuda()
    if not train(model,pictures,labels,output,digest(plan)):
        atomic_json(output/'progress.json',{'state':'paused','updated_utc':now()})
        return None
    held = evaluate(model,train_data,hold,corpus,'hold',SCORES,output)
    control = totals([row['baseline'] for row in held])
    trials = {cut:result(held,cut) for cut in SCORES}
    admitted = [cut for cut in SCORES if (trials[cut]['score']['matched']>=control['matched']
                                         and trials[cut]['score']['unmatched']<=control['unmatched'])]
    selected = max(admitted,key=lambda cut:(trials[cut]['score']['matched'], -trials[cut]['score']['unmatched'],cut)) if admitted else None
    cutoff = FIXED_SCORE if selected is None else selected
    development = evaluate(model,dev_data,dev,corpus,'development',(cutoff,),output)
    baseline = totals([row['baseline'] for row in development])
    score = result(development,cutoff)
    summary = {'state':'completed','baseline':baseline,'proposal_score':score,'selected_on_hold':selected,
               'development_cutoff':cutoff,'standalone':totals([row['standalone'] for row in development]),
               'scope':'Bounded center-and-extent pilot. Fixed-score replay is diagnostic if the hold policy does not pass.',
               'hold_baseline':control,'hold_trials':trials,'passes_gate':selected is not None and gate(baseline,score['score']),
               'parameters':sum(param.numel() for param in model.parameters()),'checkpoint_sha256':digest(output/'last.pt'),
               'rows_sha256':digest(output/'development.json'),'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','intake','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    options = parser.parse_args()
    options.output = output_path(options.output,options.dataset)
    with exclusive(options.output/'study.lock'), exclusive(ROOT/'.mdva/training-gpu.lock'):
        print(run(**vars(options)),flush=True)
