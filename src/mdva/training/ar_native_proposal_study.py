"""Equal-budget AR proposal comparison with and without native 4×4 detail."""

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from safetensors.torch import load_file
from scipy.ndimage import binary_dilation, find_objects, label
import torch
from torch import nn
from torch.nn import functional as F

from .ar_fragment_candidate import native_candidates
from .ar_grouped_cohorts import observation_groups
from .ar_hmi_registration import DISPLAY_RADIUS, SIZE
from .ar_protected_merge import gate, matched_ids
from .ar_weak_contrast_replay import ROOT
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


SEED, EPOCHS, PATCH, PICTURES = 17, 8, 160, 8
ARMS = ('averaged', 'native')
CUTOFFS = (.5, .65, .8, .9, .95)
MIN_PIXELS, MAX_PIXELS = 16, 1024
CENTER = (SIZE - 1) / 2
YY, XX = np.ogrid[:SIZE, :SIZE]
RADIUS = (np.hypot(YY-CENTER, XX-CENTER) / DISPLAY_RADIUS).astype(np.float32)
DISK = RADIUS <= 1.015


def block(channels_in, channels_out):
    return nn.Sequential(nn.Conv2d(channels_in,channels_out,3,padding=1,bias=False),
                         nn.BatchNorm2d(channels_out),nn.SiLU())


class LocalProposal(nn.Module):
    def __init__(self):
        super().__init__()
        self.local = nn.Sequential(block(17,24),block(24,24))
        self.context = nn.Sequential(block(24,32),block(32,32))
        self.combine = nn.Sequential(block(56,32),nn.Conv2d(32,16,1))

    def forward(self, gray, radius, native):
        detail = F.pixel_unshuffle(gray,4)
        if not native:
            detail = detail.mean(dim=1,keepdim=True).expand_as(detail)
        local = self.local(torch.cat((detail,F.avg_pool2d(radius,4)),dim=1))
        context = self.context(F.avg_pool2d(local,4))
        combined = torch.cat((local,F.interpolate(context,size=local.shape[-2:],mode='bilinear',align_corners=False)),dim=1)
        return F.pixel_shuffle(self.combine(combined),4)


def source_pair(data, row, lut):
    with Image.open(data.source(row['uri'])) as im:
        gray = np.array(im.convert('L').point(lut))
    ref = np.load(data.source(row['mask_uri']),allow_pickle=False)
    if gray.shape != (SIZE,SIZE) or gray.shape != ref.shape or ref.min() < 0:
        raise ValueError('磁图与参考区域的原生尺寸或编号不符')
    return gray, ref


def offsets(ref, rng):
    areas = np.bincount(ref.ravel())
    regions = [(areas[i],box) for i,box in enumerate(find_objects(ref),1) if box is not None]
    selections = []
    if regions:
        weights = 1 / np.sqrt([a for a,_ in regions])
        picks = rng.choice(len(regions),3,replace=len(regions)<3,p=weights/weights.sum())
        for i in picks:
            _,box = regions[i]
            y,x = [(s.start+s.stop)//2+d for s,d in zip(box,rng.integers(-28,29,2),strict=True)]
            selections.append((y,x))
    while len(selections)<4:
        phi, distance = rng.uniform(0.,2*np.pi), DISPLAY_RADIUS*np.sqrt(rng.random())
        selections.append((CENTER+np.sin(phi)*distance,CENTER+np.cos(phi)*distance))
    for y,x in selections:
        ty,tx = [min(max(int(v)-PATCH//2,0),SIZE-PATCH)//4*4 for v in (y,x)]
        yield np.s_[ty:ty+PATCH,tx:tx+PATCH]


def objective(logits, target, valid):
    value = logits.float()
    p = value.sigmoid() * valid
    loss = F.binary_cross_entropy_with_logits(value,target,reduction='none')
    loss = (loss * (1 + 3*target) * valid).sum() / valid.sum().clamp_min(1.)
    score = (2*(p*target).sum() + 1) / (p.sum() + (target * valid).sum() + 1)
    return .5 * (loss + 1 - score)


def isolated_proposals(probability, anchor, cutoff):
    """Add bounded components only where they cannot alter an existing candidate."""
    candidates,n = label((probability >= cutoff) & DISK)
    areas = np.bincount(candidates.ravel(),minlength=n+1)
    blocked = np.unique(candidates[binary_dilation(anchor)])
    keep = (areas >= MIN_PIXELS) & (areas <= MAX_PIXELS)
    keep[blocked] = False
    keep[0] = False
    additions = keep[candidates]
    return anchor | additions, additions, int(keep.sum())


def status(output,state,**details):
    atomic_json(output/'progress.json',{'state':state,'pid':os.getpid(),'updated_utc':now(),**details})


def train(data, fit, arm, lut, output, identity, initial):
    model = LocalProposal().cuda()
    model.load_state_dict(initial)
    optim = torch.optim.AdamW(model.parameters(),lr=.001)
    path = output/arm/'last.pt'
    history = []
    if path.exists():
        saved = load_checkpoint(path)
        if saved['protocol_sha256'] != identity or saved['arm'] != arm:
            raise ValueError('局部检测检查点身份变化')
        model.load_state_dict(saved['model'])
        optim.load_state_dict(saved['optimizer'])
        history = saved['history']
    limits = Resources()
    model.train()
    steps = len(fit)//PICTURES
    for epoch in range(len(history)+1,EPOCHS+1):
        rng = np.random.default_rng(SEED+epoch)
        weighted_loss = 0.
        for step,indices in enumerate(np.array_split(rng.permutation(len(fit)),steps),1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已请求暂停，恢复后从最后完整轮继续')
            xn,yn,rn = [],[],[]
            for i in indices:
                gray,ref = source_pair(data,fit[i],lut)
                for region in offsets(ref,rng):
                    xn.append(gray[region].copy())
                    yn.append((ref[region] > 0))
                    rn.append(RADIUS[region])
            x,y,r = (torch.from_numpy(np.stack(batch)[:,None]).cuda().float() for batch in (xn,yn,rn))
            optim.zero_grad(set_to_none=True)
            with torch.autocast('cuda',dtype=torch.bfloat16):
                logits = model(x/255.,r,arm=='native')
            loss = objective(logits,y,r<=1.015)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(),10.,error_if_nonfinite=True)
            optim.step()
            weighted_loss += float(loss.detach())
            if step==1 or step%8==0:
                status(output,'running',phase='training',arm=arm,epoch=epoch,epochs=EPOCHS,step=step,
                       steps=steps,completed_epoch=len(history),resource=limits.sample())
        history.append({'epoch':epoch,'loss':weighted_loss/steps,'updates':epoch*steps,'resource':limits.sample()})
        checkpoint = {'protocol_sha256':identity,'arm':arm,'model':model.state_dict(),
                      'optimizer':optim.state_dict(),'history':history}
        commit(path,lambda stream:torch.save(checkpoint,stream))
        atomic_json(output/arm/'metrics.json',history)
    return model.eval()


def summarize(rows, choices):
    original = totals([r['baseline'] for r in rows])
    result = {}
    for arm, cutoff in choices:
        key = f'{arm}:{cutoff}'
        values = [row['trials'][key] for row in rows]
        score = totals([v['score'] for v in values])
        lost = sum(len(v['lost']) for v in values)
        result[key] = {'score':score,'gained':sum(len(v['gained']) for v in values),'lost':lost,
                       'tiny_gained':sum(len(v['tiny_gained']) for v in values),
                       'zero_overlap_gained':sum(len(v['zero_overlap_gained']) for v in values),
                       'added':sum(v['added'] for v in values),'eligible':not lost and gate(original,score)}
    return {'images':len(rows),'baseline':original,'trials':result}


@torch.inference_mode()
def replay(part,data,freeze,choices,models,anchor_for,lut,output,identity):
    records = {r['uri']:r for r in data.rows}
    rows = []
    limits = Resources()
    latitude = torch.from_numpy(RADIUS[None,None]).cuda()
    names = sorted({arm for arm,_ in choices})
    for n,(uri,original) in enumerate(freeze.items(),1):
        if (output/'PAUSE').exists():
            raise InterruptedError('已请求暂停，逐图诊断可恢复')
        path = output/part/f'{n:03}.json'
        row = read(path)
        if row is None:
            gray,ref = source_pair(data,records[uri],lut)
            anchor = anchor_for(data,uri,part)
            if pair_regions(anchor,ref,'AR') != original:
                raise ValueError(f'冻结候选未复现 {uri}')
            x = torch.from_numpy(gray[None,None]).cuda().float()/255.
            maps = {}
            for arm in names:
                p = models[arm](x,latitude,arm=='native').sigmoid()
                if not torch.isfinite(p).all():
                    raise ValueError('局部分支包含非有限值')
                maps[arm] = p[0,0].cpu().numpy()
            ids,sizes = np.unique(ref,return_counts=True)
            tiny = {int(i) for i,a in zip(ids,sizes,strict=True) if i and a<256}
            misses = set(map(int,ids)) - set(map(int,np.unique(ref[anchor]))) - {0}
            before = matched_ids(original)
            trials = {}
            for arm,cutoff in choices:
                result, _, added = isolated_proposals(maps[arm],anchor,cutoff)
                score = pair_regions(result,ref,'AR') if added else original
                new = matched_ids(score)
                if score['candidates'] != original['candidates'] + added or (before-new):
                    raise ValueError('独立提议破坏了原有实例')
                gained = new-before
                trials[f'{arm}:{cutoff}'] = {'score':score,'gained':sorted(gained),'lost':sorted(before-new),
                    'tiny_gained':sorted(gained & tiny),'zero_overlap_gained':sorted(gained & misses),'added':added}
            row = {'uri':uri,'baseline':original,'trials':trials,'protocol_sha256':identity}
            atomic_json(path,row)
        if row['uri']!=uri or row['protocol_sha256']!=identity or row['baseline']!=original:
            raise ValueError('局部检测逐图缓存身份变化')
        rows.append(row)
        if n%8==0 or n==len(freeze):
            status(output,'running',phase=part,processed=n,total=len(freeze),resource=limits.sample())
    atomic_json(output/f'{part}.json',rows)
    return summarize(rows,choices)


def run(dataset, training, candidate, transfer, package, output):
    configure_environment()
    cv2.setNumThreads(1)
    definition = read(training/'protocol.json')
    version, receipt = read(candidate/'candidate.json'), read(candidate/'summary.json')
    baseline = read(transfer/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (definition,version,receipt,baseline))
            or definition['manifest_sha256'] != manifest or version['data_sha256'] != manifest
            or version['source_sha256'] != digest(transfer/'summary.json')
            or receipt['version_sha256'] != digest(candidate/'candidate.json')
            or receipt['rows_sha256'] != digest(candidate/'masks.json')
            or version['auxiliary_sha256'] != digest(candidate/'auxiliary.safetensors')
            or baseline['development_sha256'] != digest(transfer/'development.json')
            or any(digest(Path(__file__).with_name(n)) != h for n,h in version['code'].items())):
        raise ValueError('局部候选实验所引用的数据或权重改变')
    data = SegmentationDataset(dataset,'AR','train')
    fit, hold = set(definition['training_uris']),set(definition['hold_uris'])
    if (len(fit)!=384 or len(hold)!=96 or fit & hold
            or any(fit & members and hold & members for members in (
                {r['uri'] for r in g} for g in observation_groups(data.rows)))):
        raise ValueError('训练或留出名单不一致或发生组泄漏')
    lookup = {r['uri']:r for r in data.rows}
    masks = {r['uri']:r for r in read(candidate/'masks.json')}
    plan = {'manifest_sha256':manifest,'baseline_sha256':version['source_sha256'],
            'hold_sha256':digest(transfer/'hold.json'),'candidate_sha256':receipt['version_sha256'],
            'fit_sha256':digest(training/'protocol.json'),'code_sha256':digest(__file__),
            'arms':list(ARMS),'seed':SEED,'epochs':EPOCHS,'patch':PATCH,'updates':EPOCHS*len(fit)//PICTURES,
            'cutoffs':list(CUTOFFS),'component_pixels':[MIN_PIXELS,MAX_PIXELS],
            'fit_images':len(fit),'hold_images':len(hold),'test_accessed':False,'deployed':False,
            'gate':'Independent native components only. Use frozen hold to choose a cutoff with no lost match, no increase in unmatched and ≥10% reduction in misses or unmatched.'}
    protocol = output/'protocol.json'
    if protocol.exists() and read(protocol) != plan:
        raise ValueError('局部检测方案已冻结')
    atomic_json(protocol,plan)
    identity = digest(protocol)
    primary, card = load_model(package,device='cpu')
    aux, _ = load_model(package,device='cpu')
    if card['weights_sha256'] != version['anchor_sha256']:
        raise ValueError('锚点权重变化')
    aux.load_state_dict(load_file(str(candidate/'auxiliary.safetensors'),device='cpu'))
    lut = version['display_lut']

    def anchor_for(pool,uri,part):
        if part=='hold':
            with Image.open(pool.source(uri)) as img:
                return native_candidates(img,primary,aux,lut,card['config']['size'],'cuda')[0] > 0
        entry = masks[uri]
        path = candidate/entry['asset']
        if digest(path)!=entry['mask_sha256']:
            raise ValueError('原生候选删改')
        with Image.open(path) as im:
            return np.asarray(im) > 0

    def frozen(part, scope):
        rows = {r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/f'{part}.json')}
        if set(rows)!=scope or totals(list(rows.values()))!=baseline[part]['arms']['with_short_fallback']['score']:
            raise ValueError('局部检测评价名单不同于冻结对照')
        return rows

    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.73)
        torch.manual_seed(SEED)
        initial = LocalProposal().state_dict()
        models = {arm:train(data,[lookup[u] for u in sorted(fit)],arm,lut,output,identity,initial) for arm in ARMS}
        primary,aux = primary.cuda().eval(),aux.cuda().eval()
        choices = [(arm,c) for arm in ARMS for c in CUTOFFS]
        held = replay('hold',data,frozen('hold',hold),choices,models,anchor_for,lut,output,identity)
        selected = []
        for arm in ARMS:
            eligible = [c for c in CUTOFFS if held['trials'][f'{arm}:{c}']['eligible']]
            if eligible:
                selected.append((arm,max(eligible,key=lambda c:(held['trials'][f'{arm}:{c}']['gained'],c))))
        atomic_json(output/'hold-selection.json',{'selected':selected,**held})
        development = None
        if selected:
            dev = SegmentationDataset(dataset,'AR','validation')
            development = replay('development',dev,frozen('development',{r['uri'] for r in dev.rows}),
                                 selected,models,anchor_for,lut,output,identity)
    result = {'state':'completed','hold':held,'development':development,'selected':selected,
        'checkpoints':{arm:digest(output/arm/'last.pt') for arm in ARMS},
        'protocol_sha256':identity,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    status(output,'completed')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','training','candidate','transfer','package','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'):
        try:
            run(**vars(args))
        except InterruptedError as exc:
            status(args.output,'paused',reason=str(exc))
        except Exception as exc:
            status(args.output,'failed',error=str(exc))
            raise
