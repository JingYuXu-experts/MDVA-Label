"""Inventory small, weak and near-limb examples in the frozen AR training source."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects

from .ar_fits_display_bridge import allocate
from .ar_hmi_registration import DISPLAY_RADIUS
from .ar_missed_field_audit import field_stats
from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_region_join import load_region_mapping
from .journal import read
from .runtime import Resources, digest, exclusive, now, output_path


SMALL_PIXELS = 256
LIMB_RADIUS = .90
WEAK_FIELD = 200.
DISPLAY_WEAK = 12.


def validate_field(record):
    current = record['folder']/'aligned-los.npy'
    if (record.get('quality')!=0 or record['units']!='Gauss' or record['field']!='B_LOS'
            or digest(current)!=record['array_sha256']):
        raise ValueError('原始磁场配准文件或来源不符')
    return np.load(current,allow_pickle=False)


def inventory(data, item, mapping, aligned):
    ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
    if ref.shape!=(1024,1024) or not np.issubdtype(ref.dtype,np.integer) or int(ref.min())<0:
        raise ValueError('冻结标注网格或实例编号无法解释')
    with Image.open(data.source(item['uri'])) as image:
        gray = np.asarray(image.convert('L'))
    if gray.shape!=ref.shape:
        raise ValueError('图像与标注使用不同网格')
    counts = item['mask_statistics']['pixels']
    field = validate_field(aligned) if aligned else None
    if field is not None and field.shape!=ref.shape:
        raise ValueError('原始磁场网格与标注不符')
    stem = Path(item['uri']).stem
    disk_neutral = float(np.median(gray[256:768:4,256:768:4]))
    boxes = find_objects(ref,max_label=max(map(int,counts)))
    regions = []
    for identity,window in enumerate(boxes,1):
        if window is None:
            continue
        local = ref[window]==identity
        stats = field_stats(field,local,window)
        if stats['area']!=counts[str(identity)]:
            raise ValueError('实例像素数量与冻结清单不同')
        displayed = float(np.quantile(np.abs(gray[window][local].astype(np.float32)-disk_neutral),.95))
        noaa = mapping.get((stem,identity), set())
        y,x = window
        regions.append({'id':identity,'noaa':next(iter(noaa)) if len(noaa)==1 else None,
                        'bbox_xyxy':[x.start,y.start,x.stop,y.stop],
                        'display_p95_distance_from_disk_median':displayed, **stats})
    if len(regions)!=sum(int(i)>0 for i in counts):
        raise ValueError('未完整统计人工区域')
    return {'uri':item['uri'],'date':item['date'],'time_utc':item['time_utc'],
            'registered_field':bool(aligned),'regions':regions}


def group_names(region):
    small = region['area']<SMALL_PIXELS
    limb = region['radius_fraction']>=LIMB_RADIUS
    display_weak = region['display_p95_distance_from_disk_median']<=DISPLAY_WEAK
    groups = ['all']
    if small:
        groups.append('small')
    if limb:
        groups.append('near_limb')
    if display_weak:
        groups.append('low_display_contrast')
    if small and limb:
        groups.append('small_near_limb')
    if small and display_weak:
        groups.append('small_low_display_contrast')
    if region['state']=='measured':
        groups.append('physical_measured')
        if region['absolute_p95_gauss']<=WEAK_FIELD:
            groups.append('weak_measured_field')
            if small:
                groups.append('weak_measured_small')
            if limb:
                groups.append('weak_measured_near_limb')
    return groups


def summarize(rows, group_by_uri):
    found = {}
    for image in rows:
        group = group_by_uri.get(image['uri'])
        for region in image['regions']:
            for key in group_names(region):
                result = found.setdefault(key,{'regions':0,'dates':set(),'registered_noaa':set(),
                                              'groups':set(),'years':Counter(),'with_noaa':0})
                result['regions'] += 1
                result['dates'].add(image['date'])
                result['groups'].add(group if group is not None else image['date'])
                result['years'][image['date'][:4]] += 1
                if region['noaa'] is not None:
                    result['registered_noaa'].add(region['noaa'])
                    result['with_noaa'] += 1
    return {k:{**v,'dates':len(v['dates']),'registered_noaa':len(v['registered_noaa']),'groups':len(v['groups'])}
            for k,v in found.items()}


def run(dataset, review, intake, corpus, physical, cohorts, output):
    cv2.setNumThreads(1)
    papers,geometry,archive = (read(p/'summary.json') for p in (review,intake,corpus))
    manifest = digest(dataset/'manifest-hashes.json')
    selection = read(cohorts)
    if (any(r['test_accessed'] or r['state']!='completed' for r in (papers,geometry,archive))
            or papers['cases_sha256']!=digest(review/'cases.json')
            or papers['geometry_sha256']!=geometry['geometry_sha256']
            or selection['test_accessed'] or selection['split']!='train' or selection['manifest_sha256']!=manifest
            or read(corpus/'protocol.json')['manifest_sha256']!=manifest
            or any(digest(corpus/(name+'.json'))!=archive['rows_sha256'][name] for name in ('fit','hold'))):
        raise ValueError('训练覆盖审计输入未冻结或不一致')
    cohorts_index = {}
    for i, group in enumerate(selection['groups']):
        for uri in group['uris']:
            if uri in cohorts_index:
                raise ValueError('冻结分组重复')
            cohorts_index[uri] = i
    sources,receipts = allocate(physical)
    train = SegmentationDataset(dataset,'AR','train')
    dev = SegmentationDataset(dataset,'AR','validation')
    train_sources = {r['uri']:r for r in train.rows}
    dev_sources = {r['uri']:r for r in dev.rows}
    if train_sources.keys()!=cohorts_index.keys() or train_sources.keys()&dev_sources.keys():
        raise ValueError('训练分组不完整或与开发图重叠')
    mapping_file = train.source('@ssafd/AR/MASK-NOAA.xlsx')
    mapping = load_region_mapping(mapping_file)
    cases = read(review/'cases.json')
    case_keys = {(c['uri'],c['reference']):c for c in cases}
    if len(case_keys)!=24 or any(c['uri'] not in dev_sources for c in cases):
        raise ValueError('案例必须为冻结的24处开发图完全漏检')
    protocol = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'sources':receipts,
                'cases_sha256':papers['cases_sha256'],'mapping_sha256':digest(mapping_file),
                'corpus_sha256':digest(corpus/'summary.json'),'cohorts_sha256':digest(cohorts),
                'group_rules':{'area_lt':SMALL_PIXELS,'radius_gte':LIMB_RADIUS,'physical_p95_at_most':WEAK_FIELD,
                               'display_p95_at_most':DISPLAY_WEAK},'test_accessed':False}
    if (output/'protocol.json').exists() and read(output/'protocol.json')!=protocol:
        raise ValueError('冻结覆盖口径发生变化')
    atomic_json(output/'protocol.json',protocol)
    fit,hold = ({r['uri'] for r in read(corpus/(name+'.json'))} for name in ('fit','hold'))
    if len(fit)!=288 or len(hold)!=96 or len(fit&hold) or not ((fit|hold)<=train_sources.keys()):
        raise ValueError('训练子集不完整')
    all_train = []
    resources = Resources('cpu')
    for i,item in enumerate(train.rows,1):
        all_train.append(inventory(train,item,mapping,sources['train'].get(item['uri'])))
        if i%128==0 or i==len(train):
            atomic_json(output/'progress.json',{'state':'auditing','images':i,'total':len(train),
                                               'resource':resources.sample(),'updated_utc':now()})
    selected_dev = []
    for uri in sorted({c['uri'] for c in cases}):
        item = inventory(dev,dev_sources[uri],mapping,sources['validation'].get(uri))
        regions = []
        for region in item['regions']:
            source = case_keys.get((uri,region['id']))
            if source:
                if region['area']!=source['field']['area'] or region['state']!=source['field']['state']:
                    raise ValueError('开发案例复算差异')
                regions.append({**region,'case_id':source['id'],'state_of_identity':'reference_mapping_only'})
        selected_dev.append({**item,'regions':regions})
    registered = [r for r in all_train if r['registered_field']]
    sets = {'training':all_train,'training_fit_288':[r for r in all_train if r['uri'] in fit],
            'training_hold_96':[r for r in all_train if r['uri'] in hold],
            'registered_train_subset':registered,'development_complete_misses':selected_dev}
    result = {k:{'images':len(v),'by_target':summarize(v,cohorts_index)} for k,v in sets.items()}
    atomic_json(output/'train.json',all_train)
    atomic_json(output/'misses.json',selected_dev)
    summary = {'state':'completed','sets':result,'registered_field_training_images':len(registered),
               'scope':'The 241 registered training images are a selected archive. Field counts describe that subset only.',
               'train_sha256':digest(output/'train.json'),'misses_sha256':digest(output/'misses.json'),
               'protocol_sha256':digest(output/'protocol.json'),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',summary)
    atomic_json(output/'progress.json',{'state':'completed','updated_utc':now()})
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','review','intake','corpus','physical','cohorts','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    arguments = parser.parse_args()
    arguments.output = output_path(arguments.output,arguments.dataset)
    with exclusive(arguments.output/'study.lock'):
        data = run(**vars(arguments))
        print({key:value['images'] for key,value in data['sets'].items()},flush=True)
