"""Train two fixed-budget candidate-centred AR refiners on the sealed training corpus."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader,TensorDataset

from .ar_roi_corpus import GRID
from .ar_weak_contrast_replay import ROOT
from .durable import atomic_checkpoint,atomic_json
from .journal import read
from .models import UNet
from .reviewed_train import seed_all
from .runtime import Resources,configure_environment,digest,exclusive,now,output_path


ARMS = ('probability_and_seed','magnetogram_probability_and_seed')
BATCH = 8
EPOCHS = 4
SEED = 17


def load_crops(root,samples):
    arrays = []
    for row in samples:
        path = root/row['file']
        if digest(path)!=row['sha256']:
            raise ValueError('局部训练样本的摘要改变')
        with np.load(path,allow_pickle=False) as file:
            patch = file['pixels']
        if patch.dtype!=np.uint8 or patch.shape!=(len(row['examples']),4,GRID,GRID):
            raise ValueError('局部图像与实例蒙版网格不符')
        arrays.append(patch)
    pixels = torch.from_numpy(np.concatenate(arrays))
    return TensorDataset(pixels)


def network():
    model = UNet(16)
    model.encoders[0].layers[0] = nn.Conv2d(3,16,3,padding=1)
    return model


def tensor_inputs(batch,arm,device='cuda'):
    values = batch.to(device,non_blocking=True).float()
    values[:,:2] /= 255.
    if arm==ARMS[0]:
        values[:,0] = 0
    return values[:,:3],values[:,3:]


def objective(logits,target):
    logits = logits.float()
    p = logits.sigmoid()
    overlap = (p*target).sum(dim=(2,3))
    denom = p.sum(dim=(2,3))+target.sum(dim=(2,3))
    return .5*F.binary_cross_entropy_with_logits(logits,target)+.5*(1-(2*overlap+1)/(denom+1)).mean()


@torch.inference_mode()
def measure(model,hold,arm):
    model.eval()
    dice = []
    for (batch,) in DataLoader(hold,batch_size=BATCH,pin_memory=True):
        x,y = tensor_inputs(batch,arm)
        with torch.autocast('cuda',dtype=torch.bfloat16):
            logits = model(x)
        if not torch.isfinite(logits).all():
            raise ValueError('局部轮廓阈值组出现非有限数值')
        pred = logits>=0
        dice.extend(((2*(pred & (y>0)).sum(dim=(2,3))+1)/(pred.sum(dim=(2,3))+y.sum(dim=(2,3))+1)).flatten().tolist())
    return float(np.mean(dice))


def run(dataset,corpus,output):
    configure_environment()
    output = output_path(output,dataset)
    receipt,recipe = (read(corpus/name) for name in ('summary.json','protocol.json'))
    if (receipt['state']!='completed' or receipt['test_accessed'] or recipe['split']!='train'
            or receipt['protocol_sha256']!=digest(corpus/'protocol.json')
            or receipt['inventory_sha256']!=digest(corpus/'inventory.json')
            or recipe['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只允许身份可核验的训练组局部样本')
    protocol = {'code_sha256':digest(__file__),'model_code_sha256':digest(Path(__file__).with_name('models.py')),
                'corpus_sha256':digest(corpus/'summary.json'),'grid':GRID,'seed':SEED,'arms':list(ARMS),'epochs':EPOCHS,
                'batch_size':BATCH,'optimizer':'AdamW','lr':.001,'loss':'equal BCE and Dice',
                'threshold':.5,'test_accessed':False,'deployed':False,'evaluation_checkpoint':'last fixed epoch'}
    path = output/'protocol.json'
    if path.exists() and read(path)!=protocol:
        raise ValueError('局部训练实验协议不同')
    atomic_json(path,protocol)
    protocol_sha = digest(path)
    inventory = read(corpus/'inventory.json')
    data = {split:load_crops(corpus/split,rows) for split,rows in inventory.items()}
    if {k:len(v) for k,v in data.items()}!={k:r['crops'] for k,r in receipt['partitions'].items()}:
        raise ValueError('局部样本数量与冻结计划不符')
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise ValueError('局部训练使用已验收的GPU和BF16')
    results = {}
    with exclusive(ROOT/'.mdva/training-gpu.lock'):
        torch.cuda.set_per_process_memory_fraction(.75)
        for arm in ARMS:
            torch.cuda.reset_peak_memory_stats()
            resource = Resources('cuda')
            folder = output/arm
            seed_all(SEED)
            model = network().cuda()
            optim = torch.optim.AdamW(model.parameters(),lr=.001)
            checkpoint = folder/'last.pt'
            history,steps = [],0
            if checkpoint.exists():
                saved = torch.load(checkpoint,map_location='cpu',weights_only=True)
                if saved['protocol_sha256']!=protocol_sha or saved['arm']!=arm:
                    raise ValueError('局部训练检查点身份不符')
                model.load_state_dict(saved['model'])
                optim.load_state_dict(saved['optimizer'])
                history,steps = saved['history'],saved['steps']
                del saved
            for epoch in range(len(history),EPOCHS):
                if (output/'PAUSE').exists() or (folder/'PAUSE').exists():
                    result = {'state':'paused','arm':arm,'completed_epoch':len(history),'updated_utc':now()}
                    atomic_json(output/'progress.json',result)
                    return result
                model.train()
                generator = torch.Generator().manual_seed(SEED+epoch*100003)
                loader = DataLoader(data['fit'],batch_size=BATCH,shuffle=True,generator=generator,pin_memory=True)
                loss_sum = 0.
                for index,(batch,) in enumerate(loader,1):
                    x,y = tensor_inputs(batch,arm)
                    optim.zero_grad(set_to_none=True)
                    with torch.autocast('cuda',dtype=torch.bfloat16):
                        value = objective(model(x),y)
                    if not torch.isfinite(value):
                        raise ValueError('局部轮廓损失非有限')
                    value.backward()
                    torch.nn.utils.clip_grad_norm_(model.parameters(),max_norm=5.,error_if_nonfinite=True)
                    optim.step()
                    steps += 1
                    loss_sum += float(value.detach())
                    if index%32==0:
                        info={'state':'training','arm':arm,'completed_epoch':epoch,'step_in_epoch':index,
                              'steps_per_epoch':len(loader),'resource':resource.sample(),'updated_utc':now()}
                        atomic_json(output/'progress.json',info)
                stats = {'epoch':epoch+1,'training_loss':loss_sum/len(loader),
                         'holdout_crop_dice':measure(model,data['hold'],arm),'resource':resource.sample()}
                history.append(stats)
                record = {'model':model.state_dict(),'optimizer':optim.state_dict(),'history':history,'steps':steps,
                          'protocol_sha256':protocol_sha,'arm':arm}
                atomic_checkpoint(checkpoint,record)
                atomic_json(folder/'metrics.json',history)
                print({'arm':arm,**stats},flush=True)
            results[arm] = {'steps':steps,'epochs':len(history),'holdout_crop_dice':history[-1]['holdout_crop_dice'],
                            'last_checkpoint_sha256':digest(checkpoint)}
    report = {'state':'trained','results':results,'protocol_sha256':protocol_sha,'test_accessed':False,
              'deployed':False,'updated_utc':now(),'scope':'Crop holdout is training-only; full-disk development evaluation separate'}
    atomic_json(output/'training.json',report)
    atomic_json(output/'progress.json',{'state':'trained','updated_utc':now()})
    return report


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','corpus','output'):
        p.add_argument('--'+name,required=True,type=Path)
    a = p.parse_args()
    target = output_path(a.output,a.dataset)
    with exclusive(target/'study.lock'):
        try:
            print(run(**vars(a)),flush=True)
        except Exception as error:
            atomic_json(target/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
