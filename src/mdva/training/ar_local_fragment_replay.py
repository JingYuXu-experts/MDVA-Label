"""Compare short and evidence-guided local joins on the frozen protected AR output."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation, binary_erosion, label
from scipy.spatial import cKDTree
from skimage.graph import route_through_array
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_candidate_field_evidence import training_pool
from .ar_hmi_registration import DISPLAY_RADIUS
from .ar_instance_guard import components, protect
from .ar_protected_candidate_audit import box_gap
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_small_extent_guard import checked_model
from .ar_three_view_select import as_mask, prepare
from .ar_training_coverage import validate_field
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_frozen
from .durable import atomic_json, commit
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path


DISTANCES = (8,16,24)
MODES = ('distance','prediction','field')
MAX_DISTANCE = max(DISTANCES)
MARGIN = 6


@dataclass(frozen=True)
class Bridge:
    left: int
    right: int
    distance: int
    coordinates: np.ndarray
    support: float
    magnetic: float | None

    def record(self):
        return {'identities':[self.left,self.right],'distance':self.distance,'path':self.coordinates.tolist(),
                'prediction_support':self.support,'magnetic_support':self.magnetic}


def contour(candidate):
    pixels = candidate.patch&~binary_erosion(candidate.patch)
    return np.argwhere(pixels)+np.asarray(candidate.box)[[0,2]]


def independent(candidate, primary):
    y0,y1,x0,x1 = candidate.box
    values = primary[y0:y1,x0:x1][candidate.patch]
    return candidate.area>=512 and np.mean(values>=.50)>=.80 and np.mean(values>=.70)>=.40


def route(raster, left, right, start, end, distance, scores, field_record, mode):
    y0,x0 = np.maximum(np.minimum(start,end)-MARGIN,0)
    y1,x1 = np.minimum(np.maximum(start,end)+MARGIN+1,raster.shape)
    box = np.s_[y0:y1,x0:x1]
    local = raster[box]
    unrelated = (local>0)&(local!=left)&(local!=right)
    # Include a one-pixel halo from the third component even outside this path window.
    top,bottom,left_edge,right_edge = max(0,y0-1),min(raster.shape[0],y1+1),max(0,x0-1),min(raster.shape[1],x1+1)
    surrounding = raster[top:bottom,left_edge:right_edge]
    blocked = binary_dilation((surrounding>0)&(surrounding!=left)&(surrounding!=right))
    blocked = blocked[y0-top:y1-top,x0-left_edge:x1-left_edge]
    p = scores[box]
    weight = np.ones(p.shape,dtype=float)
    if mode!='distance':
        weight += 2*(1-p)
    magnetic = None
    if field_record is not None and mode=='field':
        field,registration = field_record
        values = field[box]
        dx,dy,scale = registration['adjustment_xy_scale']
        yy,xx = np.ogrid[y0:y1,x0:x1]
        inside = (np.hypot(xx-511.5-dx,yy-511.5-dy) * scale) < DISPLAY_RADIUS-4
        valid = inside & np.isfinite(values)
        background = values[valid & (local==0)]
        if len(background)<30:
            return None
        strength = float(np.quantile(abs(background),.85))
        magnetic = np.clip(abs(values)/max(12.,strength),0,2)/2
        weight[valid] += 2*(1-magnetic[valid])
        blocked |= ~valid
    elif mode=='field':
        return None
    blocked |= unrelated
    start,target = tuple(start-[y0,x0]),tuple(end-[y0,x0])
    if blocked[start] or blocked[target]:
        return None
    weight[blocked] = np.inf
    try:
        path,_ = route_through_array(weight,start,target,fully_connected=False,geometric=False)
    except ValueError:
        return None
    points = np.asarray(path,dtype=int)
    edge = tuple(points.T)
    if (not np.isfinite(weight[edge]).all() or len(points)-1>distance+6):
        return None
    additional = points[local[edge]==0]
    if not len(additional):
        return None
    index = tuple(additional.T)
    p_values = p[index]
    evidence = float(p_values.mean())
    magnetic_value = float(magnetic[index].mean()) if magnetic is not None else None
    if mode=='prediction' and (evidence<.26 or np.mean(p_values>=.20)<.65):
        return None
    if mode=='field' and (evidence<.16 or magnetic_value<.42):
        return None
    return Bridge(left,right,distance,additional+[y0,x0],evidence,magnetic_value)


def bridges(mask, primary, secondary, field_record):
    raster,_ = label(mask)
    candidates = components(mask)
    pooled = np.maximum(primary,secondary)
    boundaries = [contour(c) for c in candidates]
    trees = [cKDTree(edge) for edge in boundaries]
    anchors = [independent(part,primary) for part in candidates]
    possible = {name:[] for name in MODES}
    for i,source in enumerate(candidates):
        for j in range(i+1,len(candidates)):
            other = candidates[j]
            if (anchors[i] and anchors[j]) or box_gap(source.box,other.box)>MAX_DISTANCE:
                continue
            distance,nearest = trees[j].query(boundaries[i],p=1,distance_upper_bound=MAX_DISTANCE+1)
            k = int(np.argmin(distance))
            if not np.isfinite(distance[k]):
                continue
            actual = int(distance[k])
            start,end = boundaries[i][k],boundaries[j][nearest[k]]
            for mode in MODES:
                joined = route(raster,i+1,j+1,start,end,actual,pooled,field_record,mode)
                if joined:
                    possible[mode].append(joined)
    return raster,possible


def combine(raster, candidates, limit, mode):
    base = raster>0
    result = base.copy()
    occupied = np.zeros_like(base)
    used = set()
    actions = []
    if mode=='distance':
        key = lambda x:(x.distance,-x.support,x.left,x.right)
    else:
        key = lambda x:(-((x.magnetic or 0)+x.support),x.distance,x.left,x.right)
    for edge in sorted(candidates,key=key):
        ends = {edge.left,edge.right}
        if edge.distance>limit or ends&used:
            continue
        yy,xx = edge.coordinates.T
        if occupied[yy,xx].any():
            continue
        result[yy,xx] = True
        for a,b in ((0,0),(0,1),(0,-1),(1,0),(-1,0)):
            y,x = yy+a,xx+b
            valid = (y>=0)&(y<occupied.shape[0])&(x>=0)&(x<occupied.shape[1])
            occupied[y[valid],x[valid]] = True
        used.update(ends)
        actions.append(edge.record())
    if label(result)[1]!=int(raster.max())-len(actions):
        raise ValueError('连接实际拓扑与两候选合并不一致')
    return result,actions


def key(mode, distance):
    return f'{mode}:{distance}'


def summarize(rows, rules):
    findings = {}
    for mode,distance in rules:
        name = key(mode,distance)
        selected = [r['arms'][name] for r in rows]
        findings[name] = {'score':totals([r['score'] for r in selected]),
                          **{n:sum(len(r[n]) for r in selected) for n in ('gained','lost','actions')}}
    return findings


def pick_on_hold(values, baseline, rules):
    selected = {}
    for mode in MODES:
        choices = [rule for rule in rules if rule[0]==mode]
        def score(rule):
            item = values[key(*rule)]
            return item['score']['matched'],-item['score']['unmatched'],-item['lost'],-rule[1]
        viable = [r for r in choices if values[key(*r)]['score']['matched']>=baseline['matched']
                  and values[key(*r)]['score']['unmatched']<=baseline['unmatched']
                  and not values[key(*r)]['lost'] and values[key(*r)]['actions']]
        selected[mode] = {'rule':max(viable or choices,key=score),'qualified':bool(viable)}
    return selected


@torch.inference_mode()
def run(dataset,experiment,training,corpus,archive,package,guard,physical,legacy,output):
    configure_environment()
    cv2.setNumThreads(1)
    prior,book,strong,quiet,legacy_report = (read(p/'summary.json') for p in (training,corpus,guard,archive/'quiet',legacy))
    tplan,dplan,cplan = (read(p/'protocol.json') for p in (training,archive/'s42',corpus))
    previous_trades = read(legacy/'closing8-tradeoffs.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] or r['state']!='completed' for r in (prior,book,strong,quiet))
            or any(r['test_accessed'] or r['manifest_sha256']!=manifest for r in (tplan,dplan,cplan))
            or any(r['protocol_sha256']!=digest(path/'protocol.json') for r,path in (
                (prior,training),(book,corpus),(strong,guard)))
            or previous_trades['source_rows_sha256']!=legacy_report['rows_sha256'] or len(previous_trades['lost'])!=5
            or digest(archive/'quiet/rows.json')!=quiet['rows_sha256']
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=dplan['checkpoint_sha256']):
        raise ValueError('局部连接需要已核验的冻结图像、权重和对照')
    pools,sources = training_pool(physical,manifest)
    rules = [(mode,r) for mode in MODES for r in DISTANCES]
    plan = {'code_sha256':digest(__file__),'manifest_sha256':manifest,'physical_sources':sources,
            'guard_sha256':digest(guard/'summary.json'),'training_sha256':digest(training/'summary.json'),
            'legacy_cases_sha256':digest(legacy/'closing8-tradeoffs.json'),'rules':[key(*r) for r in rules],
            'selection':'Select once on training hold, including no lost established reference.',
            'merge':'One pair, forbid third-component contact and joining two independently supported large regions.',
            'test_accessed':False,'deployed':False}
    protocol = output/'protocol.json'
    if protocol.exists() and read(protocol)!=plan:
        raise ValueError('局部碎片连接协议改变')
    atomic_json(protocol,plan)
    identity = digest(protocol)
    torch.cuda.set_per_process_memory_fraction(.73)
    base,cfg,saved = load_frozen(experiment,MODELS[0],dataset)
    del saved
    path = training/'instance_coverage/last.pt'
    model,card = checked_model(package,path,prior['results']['instance_coverage']['development']['checkpoint_sha256'],
                               tplan['epochs'])
    if card['weights_sha256']!=tplan['weights_sha256']:
        raise ValueError('使用冻结架构配套权重')
    lut = dplan['display_luts'][dplan['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    resource = Resources()

    def predict_anchors(path, entry=None, part=None):
        with Image.open(path) as img:
            feed = img.convert('L').point(lut)
        p = predict(base,feed,cfg['config']['size'],'cuda')
        q = predict(model,feed,card['config']['size'],'cuda')
        original = regions(p,kernel)
        anchors = components(original)
        if entry:
            anchors = [c for c in prepare(corpus/part/entry['file'],entry) if c.view==0]
            if not np.array_equal(original,as_mask(anchors)):
                raise ValueError('增强基准原候选无法复现')
        merged,_ = protect(anchors,components(regions(q,kernel)),p,extra=True)
        return as_mask(merged),p,q

    def batch(part,split,selected):
        data = SegmentationDataset(dataset,'AR',split)
        by_uri = {r['uri']:r for r in data.rows}
        pathway = corpus/(part+'.json')
        expected_path = guard/(part+'.json')
        if (book['rows_sha256'][part]!=digest(pathway)
                or strong['reports'][part]['rows_sha256']!=digest(expected_path)):
            raise ValueError('保护基准原记录摘要变化')
        expected = {r['uri']:r['arms']['replace_and_supported']['score'] for r in read(expected_path)}
        items = read(pathway)
        if len(items)!=(96 if part=='hold' else 276) or set(expected)!={r['uri'] for r in items}:
            raise ValueError('固定留出或开发名单变化')
        rows = []
        for i,item in enumerate(items,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已安全暂停局部合并复算')
            uri = item['uri']
            path = output/part/f'{i:03}.json'
            current = read(path)
            if current:
                if current['protocol_sha256']!=identity or current['uri']!=uri or set(current['arms'])!={key(*r) for r in selected}:
                    raise ValueError('缓存与冻结规则不同')
            else:
                ref = np.load(data.source(by_uri[uri]['mask_uri']),allow_pickle=False)
                base,p,q = predict_anchors(data.source(uri),item,part)
                original = pair_regions(base,ref,'AR')
                if original!=expected[uri]:
                    raise ValueError('最强保护方案逐图必须精确复现')
                registered = pools[split].get(uri)
                field = None
                if registered:
                    if registered['time_utc']!=by_uri[uri]['time_utc']:
                        raise ValueError('同刻磁场证据与本图时间不符')
                    field = validate_field(registered),registered['registration']
                raster,possible = bridges(base,p,q,field)
                before = matched_ids(original)
                decisions = {}
                for mode,distance in selected:
                    after,actions = combine(raster,possible[mode],distance,mode)
                    score = pair_regions(after,ref,'AR') if actions else original
                    if score['candidates']!=original['candidates']-len(actions):
                        raise ValueError('连接不能误并其他候选')
                    matched = matched_ids(score)
                    decisions[key(mode,distance)] = {'score':score,'gained':sorted(matched-before),
                                                     'lost':sorted(before-matched),'actions':actions}
                current = {'uri':uri,'date':item['date'],'baseline':original,'arms':decisions,'field':registered is not None,
                           'protocol_sha256':identity}
                if part=='development' and any(v['actions'] for v in decisions.values()):
                    geometry = output/'masks'/f'{i:03}.npz'
                    commit(geometry,lambda stream:np.savez_compressed(stream,base=np.packbits(base,axis=1)))
                    current.update(geometry=geometry.relative_to(output).as_posix(),geometry_sha256=digest(geometry))
                atomic_json(path,current)
            rows.append(current)
            if i%16==0 or i==len(items):
                atomic_json(output/'progress.json',{'state':'running','stage':part,'pid':os.getpid(),
                                                     'processed':i,'total':len(items),'resource':resource.sample(),
                                                     'updated_utc':now()})
        atomic_json(output/(part+'.json'),rows)
        return rows

    hold = batch('hold','train',rules)
    held = summarize(hold,rules)
    hold_base = totals([r['baseline'] for r in hold])
    picked = pick_on_hold(held,hold_base,rules)
    atomic_json(output/'hold-selection.json',{'policies':picked,'results':held,'baseline':hold_base})
    selected = [row['rule'] for row in picked.values()]
    development = batch('development','validation',selected)
    results = summarize(development,selected)
    dev_base = totals([row['baseline'] for row in development])
    cases = []
    by_uri = {r['uri']:r for r in development}
    for row in previous_trades['lost']:
        current = by_uri[row['uri']]
        cases.append({'uri':row['uri'],'reference':row['reference'],'baseline':row['reference'] in matched_ids(current['baseline']),
                      'arms':{name:row['reference'] in matched_ids(value['score']) for name,value in current['arms'].items()}})
    atomic_json(output/'legacy-cases.json',cases)
    screen = SegmentationDataset(dataset,'AR','validation')
    historic = []
    for row in read(archive/'quiet/rows.json'):
        image = screen.source(row['uri'])
        if digest(image)!=row['image_sha256']:
            raise ValueError('历史筛查图像内容改变')
        mask,p,q = predict_anchors(image)
        raster,possible = bridges(mask,p,q,None)
        counts = {key(mode,gap):label(combine(raster,possible[mode],gap,mode)[0])[1] for mode,gap in selected}
        historic.append({'date':row['date'],'baseline':int(raster.max()),'arms':counts})
    old_quiet = sum(r['baseline']>0 for r in historic)
    if (len(historic)!=quiet['images'] or old_quiet!=strong['quiet_with_candidates']['replace_and_supported']):
        raise ValueError('历史筛查的受保护基准未复现')
    atomic_json(output/'quiet.json',historic)
    passers = []
    for mode,gap in selected:
        name = key(mode,gap)
        outcome = results[name]
        outcome['quiet_with_candidates'] = sum(r['arms'][name]>0 for r in historic)
        outcome['legacy_cases_recovered'] = sum(not row['baseline'] and row['arms'][name] for row in cases)
        if (picked[mode]['qualified'] and gate(dev_base,outcome['score']) and outcome['quiet_with_candidates']<=old_quiet
                and all(not row['baseline'] or row['arms'][name] for row in cases)):
            passers.append(name)
    report = {'state':'completed','policies':picked,'hold':held,'hold_baseline':hold_base,'baseline':dev_base,
              'development':results,'historical_quiet_count':len(historic),'baseline_quiet_with_candidates':old_quiet,
              'passed':passers,'test_accessed':False,'deployed':False,'protocol_sha256':identity,
              'development_sha256':digest(output/'development.json'),'resource':resource.sample(),'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for source in ('dataset','experiment','training','corpus','archive','package','guard','physical','legacy','output'):
        parser.add_argument('--'+source,required=True,type=Path)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    with exclusive(args.output/'study.lock'),exclusive(ROOT/'.mdva/training-gpu.lock'):
        try:
            report = run(**vars(args))
            atomic_json(args.output/'progress.json',{'state':'completed','updated_utc':now()})
            print(report,flush=True)
        except InterruptedError:
            atomic_json(args.output/'progress.json',{'state':'paused','updated_utc':now()})
        except Exception as error:
            atomic_json(args.output/'progress.json',{'state':'failed','error':str(error),'updated_utc':now()})
            raise
