"""Train a paired H-alpha pilot with identical native images and source-specific display handling."""

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
import torch

from . import reviewed_train as engine
from .datasets import SegmentationDataset
from .durable import atomic_json
from .fl_station_normalization import STATIONS, corrected, disk_radius_map, fit_station_profiles
from .journal import append, read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


ROOT = Path(__file__).resolve().parents[3]
ARMS = ('raw','station_tone')
SEED = 17
EPOCHS = 4
PER_STATION = 128


class StationImages(SegmentationDataset):
    profiles = None
    selected = None

    def __init__(self,directory,category,split,size=None):
        super().__init__(directory,category,split,size)
        if category!='FL' or split not in ('train','validation'):
            raise ValueError('暗条配对训练只允许训练和开发资料')
        if split=='train':
            by_uri = {row['uri']:row for row in self.rows}
            self.rows = [by_uri[uri] for uri in self.selected]

    def __getitem__(self,index):
        item = super().__getitem__(index)
        if self.profiles is not None:
            gray = item['image'][0].numpy()
            radius = disk_radius_map(gray)
            if radius is not None:
                station = self.rows[index]['instrument']
                image = corrected(gray,radius,self.profiles[station],self.profiles[STATIONS[0]],scale=True)
                item['image'] = torch.from_numpy(image[None])
        return item


def choose(train):
    generator = np.random.default_rng(SEED)
    selected = []
    for station in STATIONS:
        by_date = {}
        for row in sorted(train.rows,key=lambda r:r['uri']):
            if row['instrument']==station:
                by_date.setdefault(row['date'],row['uri'])
        records = sorted(by_date.values())
        selected.extend(generator.choice(records,min(PER_STATION,len(records)),replace=False).tolist())
    return sorted(selected)


def run(dataset, output):
    configure_environment()
    output = output_path(output,dataset)
    if (output/'summary.json').exists():
        raise ValueError('暗条试点已完成')
    fit = SegmentationDataset(dataset,'FL','train',512)
    selected = choose(fit)
    dev = SegmentationDataset(dataset,'FL','validation',512)
    profiles = fit_station_profiles()
    protocol = {'manifest_sha256':digest(dataset/'manifest-hashes.json'),'training':selected,
                'development':[row['uri'] for row in dev.rows],'profiles':profiles,'arms':ARMS,
                'code_sha256':digest(__file__),'normalization_sha256':digest(Path(__file__).with_name('fl_station_normalization.py')),
                'seed':SEED,'epochs':EPOCHS,'threshold':.5,'test_accessed':False}
    protocol['arms'] = list(ARMS)
    path = output/'protocol.json'
    if path.exists() and protocol!=read(path):
        raise ValueError('暗条试点身份发生变化')
    atomic_json(path,protocol)

    config = {'category':'FL','model':'unet','width':16,'size':512,'loss':'bce_dice','seed':SEED,
              'micro_batch':2,'effective_batch':8,'max_epochs':EPOCHS,'min_epochs':EPOCHS,'patience':12,
              'pilot_protocol_sha256':digest(path),'augment':False}
    prior_class, prior_identity = engine.SegmentationDataset,engine.code_identity
    StationImages.selected = selected
    engine.SegmentationDataset = StationImages
    engine.code_identity = lambda: {**prior_identity(),Path(__file__).name:digest(__file__)}
    rows = {}
    try:
        for arm in ARMS:
            if (output/'PAUSE').exists():
                return {'state':'paused'}
            StationImages.profiles = profiles if arm=='station_tone' else None
            folder = output/arm
            spec = {**config,'id':f'FL-station-pilot-{arm}-s17'}
            append(ROOT/'out/training-20261112-v2','development','暗条台站预处理对照',
                   f'{arm} · 固定 {len(selected)} 张训练图，开发集 {len(dev)} 张。',
                   details={'directory':str(folder),'seed':SEED,'epochs':EPOCHS})
            status = read(folder/'status.json',{})
            if status.get('state')!='completed' or status.get('completed_epoch')!=EPOCHS:
                status = engine.train(spec,dataset,folder,resume=(folder/'last.pt').exists())
            if status['state']=='paused':
                return status
            checkpoint = engine.load_checkpoint(folder/'last.pt')
            if checkpoint['epoch']!=EPOCHS or checkpoint['identity']['config']!=spec:
                raise ValueError('暗条权重轮次或身份不同')
            with exclusive(ROOT/'.mdva/training-gpu.lock'), torch.inference_mode():
                torch.cuda.set_per_process_memory_fraction(min(.75,6*2**30/torch.cuda.get_device_properties(0).total_memory))
                network,_ = engine.architecture(spec)
                network.load_state_dict(checkpoint['model'])
                network.cuda().eval()
                sample = StationImages(dataset,'FL','validation',512)
                monitor = Resources()
                for i,row in enumerate(sample.rows):
                    item = sample[i]
                    with torch.autocast('cuda',dtype=torch.float16):
                        logits = network(item['image'][None].cuda())
                    if not torch.isfinite(logits).all():
                        raise ValueError('暗条重放得到了非有限模型输出')
                    probability = logits.float().sigmoid()[0,0].cpu().numpy()
                    reference = np.load(sample.source(row['mask_uri']),allow_pickle=False)
                    if reference.shape!=probability.shape:
                        raise ValueError('暗条原图和概率图网格不同')
                    rows.setdefault(row['uri'],{'station':row['instrument'],'time_utc':row['time_utc'],
                                    'scores':{}})['scores'][arm] = pair_regions(probability>=.5,reference,'FL')
                    if i%32==0:
                        monitor.sample()
                del network
    finally:
        engine.SegmentationDataset,engine.code_identity = prior_class,prior_identity
        StationImages.profiles = None
    results = {}
    for station in ('overall',*STATIONS):
        records = [row for row in rows.values() if station=='overall' or row['station']==station]
        metrics = {arm:totals([row['scores'][arm] for row in records]) for arm in ARMS}
        baseline, current = [metrics[arm] for arm in ARMS]
        old_miss, old_extra = baseline['unmatched_references'],baseline['unmatched']
        miss, extra = current['unmatched_references'],current['unmatched']
        passed = ((miss<old_miss and miss<=.9*old_miss and extra<=old_extra)
                  or (extra<old_extra and extra<=.9*old_extra and miss<=old_miss))
        results[station] = {'images':len(records),'arms':metrics,'gate':passed}
    atomic_json(output/'images.json',rows)
    record = {'state':'completed','recorded_utc':now(),'training_images':len(selected),
              'train_by_station':dict(Counter(row['instrument'] for row in fit.rows if row['uri'] in set(selected))),
              'results':results,'protocol_sha256':digest(path),'images_sha256':digest(output/'images.json'),
              'checkpoints':{arm:digest(output/arm/'last.pt') for arm in ARMS},
              'test_accessed':False,'released':False}
    atomic_json(output/'summary.json',record)
    return record


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    run(**vars(parser.parse_args()))
