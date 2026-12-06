"""Collect paired magnetic evidence and exact reference overlap for protected AR candidates."""

from __future__ import annotations

import argparse
from collections import Counter
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_continuum_geometry import frame
from .ar_fits_display_bridge import allocate
from .ar_grouped_cohorts import observation_groups
from .ar_hmi_registration import DISPLAY_RADIUS, SIZE, correlation
from .ar_instance_guard import components, protect
from .ar_objective_filter import features
from .ar_protected_merge import RADIUS
from .ar_small_extent_guard import checked_model
from .ar_three_view_select import as_mask, prepare
from .ar_training_coverage import validate_field
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_frozen
from .durable import atomic_json
from .journal import read
from .recognition_approximate_audit import pair_regions
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


LIMB_MARGIN = 8.0
MIN_PIXEL_COVERAGE = .90


def training_pool(physical, manifest):
    pools,sources = allocate(physical)
    extra = physical/'ar-crop-physical-train216-01'
    report,protocol = read(extra/'summary.json'),read(extra/'protocol.json')
    if (any(r['test_accessed'] or r['calibration_accessed'] for r in (report,protocol))
            or report['state']!='completed' or protocol['manifest_sha256']!=manifest
            or report['protocol_sha256']!=digest(extra/'protocol.json')):
        raise ValueError('原始磁场补充归档与冻结训练源不一致')
    selected = set(protocol['selected'])
    for row in report['results']:
        if row['uri'] not in selected or row['split']!='train':
            raise ValueError('补充磁场只允许使用已登记训练图')
        if row['state']=='display_alignment_supported':
            pools['train'].setdefault(row['uri'],{**row,'folder':extra/'pairs'/str(row['id'])})
    for name in sources:
        prior = read(physical/name/'protocol.json')
        if (prior.get('dataset_sha256') or prior.get('data',{}).get('manifest-hashes.json'))!=manifest:
            raise ValueError('配准资料与相同冻结数据清单不符')
    sources[extra.name] = digest(extra/'summary.json')
    return pools,sources


def fitting_rows(rows, hold, available):
    return sorted([r for g in observation_groups(rows) if all(r['uri'] not in hold for r in g)
                   for r in g if r['uri'] in available],key=lambda r:r['uri'])


def measured_field(candidate, field, gray, alignment, display_frame):
    if field is None:
        return {'state':'unavailable','physical':None,'outside_verified_disk':False}
    offset_x,offset_y,scale = alignment['adjustment_xy_scale']
    radius = DISPLAY_RADIUS/scale
    y0,y1,x0,x1 = candidate.box
    y,x = np.where(candidate.patch)
    radius_value = np.hypot(x+x0-511.5-offset_x,y+y0-511.5-offset_y)
    outside = False
    if display_frame is not None:
        visible,dx,dy = display_frame
        svg_radius = np.hypot(x+x0-511.5-dx,y+y0-511.5-dy)
        outside = bool((radius_value>radius+LIMB_MARGIN).all() and (svg_radius>visible+LIMB_MARGIN).all())
    crop = field[y0:y1,x0:x1]
    present = np.isfinite(crop)&candidate.patch
    cover = present.sum()/candidate.area
    if cover<MIN_PIXEL_COVERAGE:
        return {'state':'field_coverage_insufficient','physical':None,'outside_verified_disk':outside}
    ymin,ymax,xmin,xmax = max(0,y0-12),min(SIZE,y1+12),max(0,x0-12),min(SIZE,x1+12)
    field_patch = field[ymin:ymax,xmin:xmax]
    local = correlation(np.clip(field_patch,-500,500),gray[ymin:ymax,xmin:xmax])
    if local is None or local<.60:
        return {'state':'local_registration_insufficient','physical':None,'outside_verified_disk':outside}
    body = np.zeros(field_patch.shape,dtype=bool)
    body[y0-ymin:y1-ymin,x0-xmin:x1-xmin] = candidate.patch
    yy,xx = np.ogrid[ymin:ymax,xmin:xmax]
    inner = np.hypot(xx-511.5-offset_x,yy-511.5-offset_y) < radius-3
    ring = binary_dilation(body,iterations=11)&~binary_dilation(body,iterations=3)&inner&np.isfinite(field_patch)
    if np.count_nonzero(ring)<64:
        return {'state':'local_background_insufficient','physical':None,'outside_verified_disk':outside}
    values = crop[present].astype(float)
    scale_gauss = float(np.quantile(abs(field_patch[ring]),.95))
    q90,q95 = np.quantile(abs(values),(.90,.95))
    pos,neg = values>=50,values<=-50
    signed_balance = abs(values.sum())/max(float(abs(values).sum()),1e-6)
    py,px = np.where(present)
    separation = 0.
    if pos.any() and neg.any():
        separation = float(np.hypot(px[pos].mean()-px[neg].mean(),py[pos].mean()-py[neg].mean())
                           /np.sqrt(candidate.area))
    row = (np.log1p(q90),np.log1p(q95),np.log1p(scale_gauss),np.log((q95+1.)/(scale_gauss+1.)),
           float(pos.mean()),float(neg.mean()),float(min(pos.mean(),neg.mean())),
           float(signed_balance),separation,float(np.mean(radius_value)/radius))
    return {'state':'measured','physical':[float(v) for v in row],'outside_verified_disk':outside}


def candidate_rows(anchors,counterparts,gray,p,q,reference,registered,field,display_info):
    reference_ids,areas = np.unique(reference[reference>0],return_counts=True)
    order = {int(n):k for k,n in enumerate(reference_ids)}
    rows = []
    alignment = registered['registration'] if registered else None
    for candidate in anchors:
        local = measured_field(candidate,field,gray,alignment,display_info)
        y0,y1,x0,x1 = candidate.box
        ids,sizes = np.unique(reference[y0:y1,x0:x1][candidate.patch],return_counts=True)
        hits = [0]*len(areas)
        for identifier,count in zip(ids,sizes,strict=True):
            if int(identifier)>0:
                hits[order[int(identifier)]] = int(count)
        rows.append({'area':candidate.area,'bbox':list(candidate.box),'display':[float(v) for v in features(
            candidate,counterparts,gray,p,q)],'hits':hits,**local})
    return reference_ids.tolist(),areas.tolist(),rows


@torch.inference_mode()
def run(dataset,experiment,training,corpus,archive,package,guard,physical,output):
    configure_environment()
    cv2.setNumThreads(1)
    prior,book,strong,quiet = (read(p/'summary.json') for p in (training,corpus,guard,archive/'quiet'))
    tplan,dplan,cplan = (read(p/'protocol.json') for p in (training,archive/'s42',corpus))
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (prior,book,strong,quiet))
            or any(r['test_accessed'] or r['manifest_sha256']!=manifest for r in (tplan,dplan,cplan))
            or any(r['protocol_sha256']!=digest(path/'protocol.json') for r,path in (
                (prior,training),(book,corpus),(strong,guard)))
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=dplan['checkpoint_sha256']
            or digest(archive/'quiet/rows.json')!=quiet['rows_sha256']):
        raise ValueError('磁场特征采集只能使用已冻结模型和开发图')
    pools,sources = training_pool(physical,manifest)
    train,dev = (SegmentationDataset(dataset,'AR',split) for split in ('train','validation'))
    train_rows,dev_rows = ({r['uri']:r for r in part.rows} for part in (train,dev))
    hold = set(tplan['hold_uris'])
    fit = fitting_rows(train.rows,hold,pools['train'])
    if len(fit)<100 or len(hold)!=96 or len(dev_rows)!=276:
        raise ValueError('训练候选与留出组的匹配资料不足或清单已改变')
    protocol = {'code_sha256':digest(__file__),'data_sha256':manifest,'guard_sha256':digest(guard/'summary.json'),
                'training_sha256':digest(training/'summary.json'),'physical_sources':sources,
                'fit_uris':[r['uri'] for r in fit],'hold_uris':sorted(hold),'development_uris':sorted(dev_rows),
                'circle_consensus_margin_pixels':LIMB_MARGIN,'negative_definition':'fully beyond both verified limbs',
                'reference_overlap_excluded_from_features':True,'test_accessed':False}
    target = output/'protocol.json'
    if target.exists() and read(target)!=protocol:
        raise ValueError('配准磁场候选采集协议变化')
    atomic_json(target,protocol)
    identity = digest(target)
    base,cfg,previous = load_frozen(experiment,MODELS[0],dataset)
    del previous
    checkpoint = training/'instance_coverage/last.pt'
    upgraded,card = checked_model(package,checkpoint,prior['results']['instance_coverage']['development']['checkpoint_sha256'],
                                  tplan['epochs'])
    if card['weights_sha256']!=tplan['weights_sha256']:
        raise ValueError('受保护候选使用了不同架构权重')
    torch.cuda.set_per_process_memory_fraction(.73)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    lut = dplan['display_luts'][dplan['arms'].index('contrast_stronger')]
    resources = Resources()
    frozen_rows,expected = {},{}
    for name in ('hold','development'):
        archived_file,protected_file = corpus/(name+'.json'),guard/(name+'.json')
        if book['rows_sha256'][name]!=digest(archived_file) or strong['reports'][name]['rows_sha256']!=digest(protected_file):
            raise ValueError('保护方案的原始结果或候选文件变化')
        frozen_rows[name] = {r['uri']:r for r in read(archived_file)}
        expected[name] = {r['uri']:r['arms']['replace_and_supported']['score'] for r in read(protected_file)}
    quiet_rows = read(archive/'quiet/rows.json')
    lanes = [('fit',train,fit,pools['train']),('hold',train,[train_rows[u] for u in sorted(hold)],pools['train']),
             ('development',dev,list(dev_rows.values()),pools['validation']),('quiet',dev,quiet_rows,{})]
    parts = {}
    for part,data,items,physical_items in lanes:
        rows = []
        for i,item in enumerate(items,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('候选采集已安全暂停')
            uri = item['uri']
            saved = output/part/f'{i:03}.json'
            cached = read(saved)
            if cached:
                if cached['protocol_sha256']!=identity or cached['uri']!=uri:
                    raise ValueError('候选缓存不属于当前协议')
            else:
                path = data.source(uri)
                if part=='quiet' and digest(path)!=item['image_sha256']:
                    raise ValueError('历史筛查图指纹变化')
                with Image.open(path) as file:
                    gray = file.convert('L')
                feed = gray.point(lut)
                p = predict(base,feed,cfg['config']['size'],'cuda')
                q = predict(upgraded,feed,card['config']['size'],'cuda')
                first = regions(p,kernel)
                old = components(first)
                if part in frozen_rows:
                    original = frozen_rows[part][uri]
                    old = [c for c in prepare(corpus/part/original['file'],original) if c.view==0]
                    if not np.array_equal(as_mask(old),first):
                        raise ValueError('旧候选几何未能复现')
                else:
                    for candidate in old:
                        candidate.view = 0
                additions = components(regions(q,kernel))
                protected = protect(old,additions,p,extra=True)[0]
                mask = as_mask(protected)
                anchors = components(mask)
                if len(anchors)!=len(protected):
                    raise ValueError('计算匹配时保护候选须互不相接')
                reference = (np.load(data.source(item['mask_uri']),allow_pickle=False)
                             if part!='quiet' else np.zeros((SIZE,SIZE),dtype=np.int16))
                baseline = pair_regions(mask,reference,'AR')
                if part in expected and baseline!=expected[part][uri]:
                    raise ValueError('强保护方案的一对一匹配未复现')
                registered = physical_items.get(uri)
                if registered and registered.get('time_utc')!=item['time_utc']:
                    raise ValueError('不能使用不同观测时刻的原始磁场')
                field = validate_field(registered) if registered else None
                g = np.asarray(gray)
                display_info = frame(g) if field is not None else None
                ids,areas,values = candidate_rows(anchors,old+additions,g,p,q,reference,registered,field,display_info)
                cached = {'uri':uri,'date':item['date'],'protocol_sha256':identity,'baseline':baseline,
                          'reference_ids':ids,'reference_areas':areas,'candidates':values,
                          'field_sha256':registered['array_sha256'] if registered else None}
                atomic_json(saved,cached)
            rows.append(cached)
            if i%16==0 or i==len(items):
                atomic_json(output/'progress.json',{'state':'running','stage':part,'pid':os.getpid(),
                                                     'processed':i,'total':len(items),'resources':resources.sample(),
                                                     'updated_utc':now()})
        atomic_json(output/(part+'.json'),rows)
        states = Counter(r['state'] for item in rows for r in item['candidates'])
        parts[part] = {'images':len(rows),'images_with_fields':sum(r['field_sha256'] is not None for r in rows),
                       'candidate_states':dict(states),'outside_verified_disk':sum(c['outside_verified_disk']
                            for item in rows for c in item['candidates']),'rows_sha256':digest(output/(part+'.json'))}
    result = {'state':'completed','parts':parts,'protocol_sha256':identity,'test_accessed':False,
              'deployed':False,'resource':resources.sample(),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','training','corpus','archive','package','guard','physical','output'):
        parser.add_argument('--'+key,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'),exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            result = run(**vars(args))
            atomic_json(args.output/'progress.json',{'state':'completed','updated_utc':now()})
            print(result,flush=True)
        except InterruptedError:
            atomic_json(args.output/'progress.json',{'state':'paused','updated_utc':now()})
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
