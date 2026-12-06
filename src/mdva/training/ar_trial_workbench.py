"""Build and score fixed AR human trials with exact research-candidate rasters."""

import argparse
import csv
from html import escape
import json
import math
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import label

from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .human_trial import analyze_rows
from .journal import read
from .recognition_approximate_audit import pair_regions
from .runtime import digest, exclusive, now, output_path


SIZE = 1024
METHODS = ('manual','assisted')


def trial_order(sample):
    first = [r['first_method'] for r in sample]
    return [(r['sample_id'],m) for r,m in zip(sample,first,strict=True)] + [
        (r['sample_id'],METHODS[1-METHODS.index(m)]) for r,m in zip(sample,first,strict=True)]


def build(dataset, trial, candidate, output):
    template = trial/'ar-human-trial.csv'
    plan = read(trial/'ar-human-trial.json')
    version, report = read(candidate/'candidate.json'), read(candidate/'summary.json')
    if (digest(template)!=plan['csv_hash'] or plan['rows']!=30 or version['test_accessed'] or report['test_accessed']
            or report['version_sha256']!=digest(candidate/'candidate.json')
            or report['rows_sha256']!=digest(candidate/'masks.json')
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('只接受已冻结的30张开发图与研究候选')
    with template.open(encoding='utf-8-sig',newline='') as f:
        cases = list(csv.DictReader(f))
    data = SegmentationDataset(dataset,'AR','validation')
    known = {r['uri']:r for r in data.rows}
    registered = {r['uri']:r for r in read(candidate/'masks.json')}
    if (len(cases)!=30 or len({r['uri'] for r in cases})!=30
            or {r['sample_id'] for r in cases}!={f'AR-{i:02}' for i in range(1,31)}
            or any(r['uri'] not in known or r['first_method'] not in METHODS for r in cases)):
        raise ValueError('试用名单、范围或顺序有误')
    rows = []
    template_html = Path(__file__).with_name('ar_trial_workbench.html')
    protocol = {'source_trial_sha256':digest(trial/'ar-human-trial.json'),'csv_sha256':digest(template),
                'dataset_sha256':version['data_sha256'],'candidate_sha256':report['version_sha256'],
                'model':version['anchor_id'],'auxiliary_seed':version['auxiliary_seed'],
                'page_sha256':digest(template_html),'builder_sha256':digest(__file__),'test_accessed':False,
                'scope':'Known development images. Two complete 30-case passes. Candidate unchanged at start of assisted task.',
                'clock':'Browser monotonic wall duration, from start before opening to saved and checked final mask.',
                'severe_miss':'No one final connected region covers at least half of a reference region.'}
    p = output/'protocol.json'
    if p.exists() and read(p)!=protocol:
        raise ValueError('建立新输出版本以保留历史试用')
    atomic_json(p,protocol)
    for row in cases:
        name, uri = row['sample_id'],row['uri']
        record = registered[uri]
        src = data.source(uri)
        raw_candidate = candidate/record['asset']
        if digest(raw_candidate)!=record['mask_sha256']:
            raise ValueError('研究候选掩膜不符')
        with Image.open(src) as photo, Image.open(raw_candidate) as mask:
            raster = np.asarray(mask)
            if photo.size!=(SIZE,SIZE) or raster.shape!=(SIZE,SIZE):
                raise ValueError('磁图与候选网格不一致')
        original = output/'images'/f'{name}.jpg'
        comparison = output/'candidates'/f'{name}.png'
        commit(original,lambda f:f.write(src.read_bytes()))
        commit(comparison,lambda f:Image.fromarray((raster>0).astype(np.uint8)*255).save(f,format='PNG'))
        rows.append({'id':name,'uri':uri,'difficulty':row['difficulty'],'order':row['first_method'],
                     'image':original.relative_to(output).as_posix(),'image_sha256':digest(original),
                     'candidate':comparison.relative_to(output).as_posix(),'candidate_sha256':digest(comparison),
                     'source_candidate_sha256':record['mask_sha256']})
    payload = {'cases':rows,'sequence':trial_order(cases),'protocol_sha256':digest(p),'dimensions':[SIZE,SIZE]}
    atomic_json(output/'catalog.json',payload)
    stamp = digest(output/'catalog.json')
    content = json.dumps({**payload,'catalog_sha256':stamp},ensure_ascii=False).replace('<','\\u003c')
    page = template_html.read_text(encoding='utf-8').replace('/* INVENTORY */',content)
    html = output/'AR三十图标注试用.html'
    commit(html,lambda f:f.write(page.encode('utf-8')))
    result = {'state':'ready_for_human_trial','cases':len(rows),'tasks':len(payload['sequence']),
              'catalog_sha256':stamp,'html_sha256':digest(html),'test_accessed':False,'verified_human_pairs':0}
    atomic_json(output/'summary.json',result)
    return result


def decode_runs(runs, size=SIZE):
    if not isinstance(runs,list) or len(runs)%2 or len(runs)>size**2:
        raise ValueError('掩膜行优先区间格式有误')
    mask = np.zeros(size**2,dtype=bool)
    end = -1
    for start, length in zip(runs[::2],runs[1::2],strict=True):
        if type(start) is not int or type(length) is not int or not 0<=start<size**2 or length<=0 or start<=end or start+length>size**2:
            raise ValueError('掩膜区间越界、重叠或非规范')
        end = start+length
        mask[start:end] = True
    return mask.reshape((size,size))


def quality(mask, reference):
    truth = reference>0
    denominator = int((truth.sum()+mask.sum()))
    dice = 2*int((truth & mask).sum())/denominator if denominator else 1.
    native, count = label(mask)
    numbers,inverse,areas = np.unique(reference,return_inverse=True,return_counts=True)
    hits = np.bincount(native.ravel().astype(np.int64)*len(numbers)+inverse.ravel(),minlength=(count+1)*len(numbers))
    hits = hits.reshape((count+1,len(numbers)))
    peak = hits[1:].max(axis=0,initial=0)
    serious = int(((2*peak<areas) & (numbers>0)).sum())
    return {'dice':dice,'severe_misses':serious,'regions':pair_regions(mask,reference,'AR')}


def score(dataset, workbench, submission, output):
    receipt = read(workbench/'summary.json')
    catalog = read(workbench/'catalog.json')
    plan = read(workbench/'protocol.json')
    if (receipt['test_accessed'] or plan['test_accessed'] or plan['dataset_sha256']!=digest(dataset/'manifest-hashes.json')
            or receipt['catalog_sha256']!=digest(workbench/'catalog.json')
            or catalog['protocol_sha256']!=digest(workbench/'protocol.json') or submission.stat().st_size>8*1024**2):
        raise ValueError('工作台、清单或记录大小不符')
    packet = read(submission)
    if not isinstance(packet,dict) or not isinstance(packet.get('operator'),str):
        raise ValueError('需要有效的试用人记录')
    operator = packet['operator'].strip()
    fields = packet.get('tasks')
    if (packet.get('schema')!='mdva-ar-trial-v1' or packet.get('catalog_sha256')!=receipt['catalog_sha256']
            or not 2<=len(operator)<=80 or not isinstance(fields,list) or len(fields)>60):
        raise ValueError('操作记录与试用版本不一致')
    case_index = {r['id']:r for r in catalog['cases']}
    data = SegmentationDataset(dataset,'AR','validation')
    by_uri = {r['uri']:r for r in data.rows}
    results = {k:{} for k in case_index}
    for i,result in enumerate(fields):
        if not isinstance(result,dict):
            raise ValueError('试用记录条目不正确')
        sample,method = catalog['sequence'][i]
        case = case_index[sample]
        seconds = result.get('seconds')
        if (result.get('id')!=sample or result.get('method')!=method or result.get('image_sha256')!=case['image_sha256']
                or result.get('candidate_sha256')!=(case['candidate_sha256'] if method=='assisted' else None)
                or type(seconds) not in (float,int) or not math.isfinite(seconds) or seconds<=0):
            raise ValueError('试用图像、操作顺序或耗时记录不符')
        ref = np.load(data.source(by_uri[case['uri']]['mask_uri']),allow_pickle=False)
        mask = decode_runs(result.get('mask_runs'))
        if not mask.any() and result.get('empty_confirmed') is not True:
            raise ValueError('空标注需要明确确认')
        results[sample][method] = {'seconds':seconds,**quality(mask,ref)}
    rows = []
    for sample,case in case_index.items():
        row = {'case_id':sample,'category':'AR','uri':case['uri'],'operator_id':operator,'order':case['order']+'_first'}
        for method,value in results[sample].items():
            row.update({method+'_seconds':str(value['seconds']),method+'_quality_dice':str(value['dice']),
                        method+'_severe_misses':str(value['severe_misses'])})
        rows.append(row)
    measurement = analyze_rows(rows,submission,expected=30)
    measurement['recorded_tasks'] = len(fields)
    measurement['catalog_sha256'] = receipt['catalog_sha256']
    measurement['quality_scope'] = 'Computed from old public development references. Independent human quality verification remains pending.'
    measurement['qa_only'] = operator.lower().startswith('qa-')
    if measurement['qa_only']:
        measurement['state'] = 'qa_only'
        measurement.pop('engineering_goal_met_by_submitted_values',None)
    dest = output/digest(submission)
    atomic_json(dest/'per-task.json',results)
    atomic_json(dest/'summary.json',measurement)
    return measurement


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command',required=True)
    for command,keys in (('build',('dataset','trial','candidate','output')),('score',('dataset','workbench','submission','output'))):
        item = sub.add_parser(command)
        for name in keys:
            item.add_argument('--'+name,type=Path,required=True)
    args = vars(parser.parse_args())
    command = args.pop('command')
    args['output'] = output_path(args['output'],args['dataset'])
    with exclusive(args['output']/'study.lock'):
        print((build if command=='build' else score)(**args),flush=True)
