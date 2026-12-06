"""Test train-fitted HMI FITS display conversion on previously opened development data."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image
from sklearn.isotonic import IsotonicRegression
import torch

from .ar_hmi_registration import DISPLAY_RADIUS, SIZE, fits_field, sample, source_grid
from .datasets import SegmentationDataset
from .durable import atomic_json
from .hmi_source_audit import tai_utc
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


STATIONS = ('ar-hmi-cohort-small-01','ar-hmi-polarity-fresh-01','ar-hmi-remaining-01')
FIELDS = np.array([-1600,-1200,-800,-500,-320,-200,-125,-80,-50,-32,-20,-12,-8,-4,
                  0,4,8,12,20,32,50,80,125,200,320,500,800,1200,1600],dtype=float)
Y,X = np.indices((SIZE,SIZE),dtype=np.float32)
DISTANCE = np.hypot(X-(SIZE-1)/2,Y-(SIZE-1)/2)


def even_selection(rows, count):
    seq = sorted(rows, key=lambda r:r['uri'])
    if len(seq)<count:
        raise ValueError('姿态及时间合格的旧开发或训练配对不足')
    return [seq[(2*i+1)*len(seq)//(2*count)] for i in range(count)]


def allocate(archive):
    pools = {'train':{},'validation':{}}
    receipts = {}
    for name in STATIONS:
        folder = archive/name
        report = read(folder/'summary.json')
        if report['test_accessed'] or report['calibration_accessed'] or report['state']!='completed':
            raise ValueError('只接受冻结的训练和开发配对归档')
        if report['protocol_sha256']!=digest(folder/'protocol.json'):
            raise ValueError('配对来源协议摘要变化')
        receipts[name] = digest(folder/'summary.json')
        for row in report['results']:
            if row['state']=='display_alignment_supported' and row['split'] in pools:
                pools[row['split']].setdefault(row['uri'],{**row,'folder':folder/'pairs'/str(row['id'])})
    return pools,receipts


def projection(pair, row, orientation, adjustment):
    source = pair['source']
    filepath = pair['folder']/source['filename']
    if digest(filepath)!=source['sha256']:
        raise ValueError('原始FITS摘要变化')
    field,header = fits_field(filepath)
    if int(header['QUALITY'])!=0 or tai_utc(header['T_REC']).isoformat()!=row['time_utc']:
        raise ValueError('FITS记录时刻或质量不合格')
    if abs((tai_utc(header['T_OBS'])-tai_utc(header['T_REC'])).total_seconds())>60:
        raise ValueError('观测和记录时刻相差超过一分钟')
    return sample(field,source_grid(header),orientation,adjustment,X,Y)


def original_gray(data, row):
    with Image.open(data.source(row['uri'])) as image:
        pixels = np.array(image.convert('L'))
    if pixels.shape!=X.shape:
        raise ValueError('原始显示图网格与已冻结假设不同')
    return pixels


def fit(data, by_uri, pairs, orientation, adjustment):
    edges = (FIELDS[1:]+FIELDS[:-1])/2
    count = np.zeros(len(FIELDS),dtype=np.int64)
    gray_sum = np.zeros(len(FIELDS),dtype=float)
    borders = []
    for pair in pairs:
        row = by_uri[pair['uri']]
        field = projection(pair,row,orientation,adjustment)
        gray = original_gray(data,row)
        sampled_field = field[::3,::3]
        valid = np.isfinite(sampled_field) & (DISTANCE[::3,::3]<.90*DISPLAY_RADIUS)
        bins = np.searchsorted(edges,sampled_field[valid])
        count += np.bincount(bins,minlength=len(FIELDS))
        gray_sum += np.bincount(bins,weights=gray[::3,::3][valid],minlength=len(FIELDS))
        borders.append(float(np.median(gray[DISTANCE>1.1*DISPLAY_RADIUS])))
    kept = count>=30
    fitted = IsotonicRegression(increasing=True).fit_transform(FIELDS[kept],gray_sum[kept]/count[kept],sample_weight=count[kept])
    return FIELDS[kept],fitted,int(round(np.median(borders)))


def render(field, points, values, background):
    output = np.full(field.shape,background,dtype=np.uint8)
    valid = np.isfinite(field) & (DISTANCE<=DISPLAY_RADIUS)
    output[valid] = np.rint(np.interp(field[valid],points,values)).astype(np.uint8)
    return output


def predicted(model, pixels, side):
    resized = Image.fromarray(pixels).resize((side,side),Image.Resampling.BILINEAR)
    x = np.array(resized,dtype=np.float32)[None,None]/255.
    with torch.inference_mode():
        logits = model(torch.from_numpy(x))
        if not torch.isfinite(logits).all():
            raise ValueError('显示域比较产生非有限分数')
        scores = torch.nn.functional.interpolate(logits.sigmoid(),size=(SIZE,SIZE),mode='bilinear',align_corners=False)
    return scores[0,0].numpy()>=.5


def run(dataset, archive, package, output):
    torch.set_num_threads(2)
    output = output_path(output,dataset)
    pools,receipts = allocate(archive)
    counts = Counter(tuple(row['registration']['orientation']) for row in pools['train'].values())
    orientation = counts.most_common(1)[0][0]
    consistent = [row for row in pools['train'].values() if tuple(row['registration']['orientation'])==orientation]
    adjustment = np.median([row['registration']['adjustment_xy_scale'] for row in consistent],axis=0)
    train = SegmentationDataset(dataset,'AR','train')
    development = SegmentationDataset(dataset,'AR','validation')
    frozen_train = {r['uri']:r for r in train.rows}
    frozen_dev = {r['uri']:r for r in development.rows}
    fit_pairs = even_selection(consistent,48)
    test_pairs = even_selection(pools['validation'].values(),48)
    if any(row['uri'] not in frozen_train for row in fit_pairs) or any(row['uri'] not in frozen_dev for row in test_pairs):
        raise ValueError('FITS对照只允许冻结训练和旧开发配对')
    plan = {'sources':receipts,'manifest_sha256':digest(dataset/'manifest-hashes.json'),'code_sha256':digest(__file__),
            'weights_sha256':digest(package/'weights.safetensors'),'package_sha256':digest(package/'model.json'),
            'orientation_training_counts':{','.join(map(str,k)):v for k,v in counts.items()},
            'orientation':orientation,'geometry_adjustment':adjustment.tolist(),
            'fit_rows':[p['uri'] for p in fit_pairs],'development_rows':[p['uri'] for p in test_pairs],
            'each_frame_geometry_fit_using_jpg':False,'test_accessed':False}
    path = output/'protocol.json'
    if path.exists() and read(path)!={**plan,'orientation':list(orientation)}:
        raise ValueError('FITS输入对照身份变化，需另建目录')
    atomic_json(path,plan)
    points,values,background = fit(train,frozen_train,fit_pairs,orientation,adjustment)
    profile = {'field_knots_gauss':points.tolist(),'display_knots_0_255':values.tolist(),'background':background,
               'orientation':orientation,'geometry_adjustment':adjustment.tolist(),'source_fit':'48 training observations'}
    atomic_json(output/'profile.json',profile)
    model,card = load_model(package,device='cpu')
    if card['id']!='AR-A0-s42':
        raise ValueError('FITS转域对照使用当前发布的AR权重')
    rows = []
    for case in test_pairs:
        row = frozen_dev[case['uri']]
        field = projection(case,row,orientation,adjustment)
        gray = original_gray(development,row)
        adapted = render(field,points,values,background)
        ref = np.load(development.source(row['mask_uri']),allow_pickle=False)
        first,second = (predicted(model,p,card['config']['size']) for p in (gray,adapted))
        valid = np.isfinite(field) & (DISTANCE<.90*DISPLAY_RADIUS)
        l1 = np.abs(gray.astype(np.int16)-adapted.astype(np.int16))
        paired = {'jpg':pair_regions(first,ref,'AR'),'from_fits':pair_regions(second,ref,'AR')}
        original_ids,adapted_ids = ({r['reference'] for r in s['matching_regions']} for s in paired.values())
        rows.append({'uri':row['uri'],'date':row['date'],'fits_sha256':case['source']['sha256'],
            'display_mae_inner_disk':float(np.mean(l1[valid])),
            'mask_self_iou':float(np.count_nonzero(first&second)/max(1,np.count_nonzero(first|second))),
            'results':paired,'gained':sorted(adapted_ids-original_ids),'lost':sorted(original_ids-adapted_ids)})
    atomic_json(output/'rows.json',rows)
    values = {k:totals([r['results'][k] for r in rows]) for k in ('jpg','from_fits')}
    result = {'state':'completed','results':values,'images':len(rows),'fit_images':len(fit_pairs),
              'found_new':sum(len(r['gained']) for r in rows),'lost_previously_matched':sum(len(r['lost']) for r in rows),
              'cases_with_losses':sum(bool(r['lost']) for r in rows),
              'median_inner_disk_gray_mae':float(np.median([r['display_mae_inner_disk'] for r in rows])),
              'median_model_mask_self_iou':float(np.median([r['mask_self_iou'] for r in rows])),
              'scope':'Development subset with already archived quality-controlled pairs. Does not certify future FITS, blind intake, or application release.',
              'released':False,'test_accessed':False,'protocol_sha256':digest(path),
              'profile_sha256':digest(output/'profile.json'),'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','archive','package','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
