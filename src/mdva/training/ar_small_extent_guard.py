"""Evaluate replacement-only use of a compact AR outline model."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import find_objects, label
import torch

from .ar_candidate_consensus import MODELS, regions
from .ar_instance_guard import components, protect
from .ar_protected_merge import RADIUS, gate, matched_ids
from .ar_three_view_select import Component, as_mask, prepare
from .ar_weak_contrast_replay import ROOT, predict
from .datasets import SegmentationDataset
from .diagnose import load_model as load_frozen
from .durable import atomic_json
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .run_locations import run_folder
from .runtime import Resources, configure_environment, digest, exclusive, now, output_path
from .train import load_checkpoint


SMALL = 256
ANCHOR_MIN, ANCHOR_MAX = 256, 1792
PROPOSAL_MIN, PROPOSAL_MAX = 48, 512
CORE_CUTS = (.50, .60, .70)
RETENTION_FLOORS = (.20, .35)
DOMINANT_FRACTION = .80
ANCHOR_SUPPORT_FRACTION = .75


@dataclass(frozen=True)
class Rule:
    source: str
    cutoff: float
    retention_floor: float

    @property
    def key(self):
        return f'{self.source}:{self.cutoff:.2f}:{self.retention_floor:.2f}'


def proposal(anchor, values, support, cutoff):
    y0,y1,x0,x1 = anchor.box
    scores = values[y0:y1,x0:x1]
    gate_pixels = anchor.patch & (scores>=cutoff)
    core,count = label(gate_pixels)
    if not count:
        return None
    areas = np.bincount(core[gate_pixels],minlength=count+1)
    winner = int(np.argmax(areas))
    area = int(areas[winner])
    if (not PROPOSAL_MIN<=area<=PROPOSAL_MAX or area>.80*anchor.area
            or area<DOMINANT_FRACTION*int(gate_pixels.sum())):
        return None
    y,x = find_objects(core)[winner-1]
    shape = core[y,x]==winner
    previous = support[y0+y.start:y0+y.stop,x0+x.start:x0+x.stop][shape]
    if np.mean(previous>=.40)<ANCHOR_SUPPORT_FRACTION:
        return None
    return Component(anchor.view,anchor.identity,(y0+y.start,y0+y.stop,x0+x.start,x0+x.stop),
                     shape,area,None,())


def replacement_cache(anchors, fields, support):
    proposals = {}
    for index,anchor in enumerate(anchors):
        if ANCHOR_MIN<=anchor.area<=ANCHOR_MAX:
            for source,values in fields.items():
                for cutoff in CORE_CUTS:
                    shape = proposal(anchor,values,support,cutoff)
                    if shape is not None:
                        proposals[index,source,cutoff] = shape
    return proposals


def replace(anchors, proposals, rule):
    result = list(anchors)
    actions = []
    for i,old in enumerate(anchors):
        new = proposals.get((i,rule.source,rule.cutoff))
        if new is None or new.area<rule.retention_floor*old.area:
            continue
        result[i] = new
        actions.append({'slot':i,'old_area':old.area,'new_area':new.area,
                        'old_box':list(old.box),'new_box':list(new.box)})
    return result,actions


def case_score(previous, anchors, proposals, rule, reference, small):
    adjusted,actions = replace(anchors,proposals,rule)
    score = pair_regions(as_mask(adjusted),reference,'AR') if actions else previous
    if score['candidates']!=len(anchors):
        raise ValueError('每处修改必须保持一对一候选身份')
    before,after = matched_ids(previous),matched_ids(score)
    return {'score':score,'gained':sorted(after-before),'lost':sorted(before-after),
            'small_before':len(small&before),'small_after':len(small&after),'actions':actions}


def summarize(rows, rules):
    return {rule.key:{'score':totals([row['arms'][rule.key]['score'] for row in rows]),
                      **{k:sum(len(row['arms'][rule.key][k]) for row in rows) for k in ('gained','lost','actions')},
                      **{k:sum(row['arms'][rule.key][k] for row in rows) for k in ('small_before','small_after')}}
            for rule in rules}


def eligible_on_hold(arm, baseline):
    return (arm['score']['matched']>=baseline['matched'] and arm['score']['unmatched']<=baseline['unmatched']
            and arm['small_after']>=arm['small_before'] and bool(arm['actions']))


def choose(rules, results, reference):
    viable = [r for r in rules if eligible_on_hold(results[r.key],reference)]
    selector = lambda r:(results[r.key]['score']['matched'],results[r.key]['small_after'],
                         -results[r.key]['lost'],-results[r.key]['actions'],r.retention_floor,r.cutoff)
    return max(viable or rules,key=selector),bool(viable)


def checked_model(package, path, expected, epochs):
    sha = digest(path)
    if sha!=expected:
        raise ValueError('需要登记的训练结束检查点')
    model,card = load_model(package,device='cpu')
    checkpoint = load_checkpoint(path)
    if checkpoint['identity']!=read(path.parent/'identity.json') or checkpoint['epoch']!=epochs:
        raise ValueError('检查点身份或轮次变化')
    model.load_state_dict(checkpoint['model'])
    return model.cuda().eval(),card


@torch.inference_mode()
def run(dataset,experiment,previous,compact,corpus,archive,package,guard,output):
    configure_environment()
    cv2.setNumThreads(1)
    prior,current,book,strong,quiet = (read(path/'summary.json') for path in
                                       (previous,compact,corpus,guard,archive/'quiet'))
    inputs = {name:read(path/'protocol.json') for name,path in
              (('previous',previous),('compact',compact),('corpus',corpus),('display',archive/'s42'))}
    guard_protocol = read(guard/'protocol.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(v['test_accessed'] or v['state']!='completed' for v in (prior,current,book,strong,quiet))
            or any(v['test_accessed'] or v['manifest_sha256']!=manifest for v in inputs.values())
            or any(r['protocol_sha256']!=digest(path/'protocol.json') for r,path in (
                (prior,previous),(current,compact),(book,corpus),(strong,guard)))
            or inputs['compact']['source_protocol_sha256']!=digest(previous/'protocol.json')
            or guard_protocol['training_sha256']!=digest(previous/'summary.json')
            or guard_protocol['corpus_sha256']!=digest(corpus/'summary.json')
            or quiet['rows_sha256']!=digest(archive/'quiet/rows.json')
            or digest(run_folder(experiment,MODELS[0])/'best.pt')!=inputs['display']['checkpoint_sha256']):
        raise ValueError('轮廓替换只能使用身份一致的冻结对照')
    families = {name:[Rule(name,c,f) for c in CORE_CUTS for f in RETENTION_FLOORS]
                for name in ('instance_coverage','small_extent')}
    rules = [rule for family in families.values() for rule in family]
    plan = {'code_sha256':digest(__file__),'data_sha256':manifest,'strong_sha256':digest(guard/'summary.json'),
            'previous_sha256':digest(previous/'summary.json'),'compact_sha256':digest(compact/'summary.json'),
            'quiet_sha256':digest(archive/'quiet/summary.json'),'rules':[r.key for r in rules],
            'anchor_pixels':[ANCHOR_MIN,ANCHOR_MAX],'proposal_pixels':[PROPOSAL_MIN,PROPOSAL_MAX],
            'topology':'Only replace existing disjoint candidates with one connected contained subset.',
            'selection':'Select at most one rule per source on the training hold only.',
            'test_accessed':False,'deployed':False}
    protocol = output/'protocol.json'
    if protocol.exists() and read(protocol)!=plan:
        raise ValueError('替换规则已冻结')
    atomic_json(protocol,plan)
    identity = digest(protocol)
    torch.cuda.set_per_process_memory_fraction(.73)
    base,config,saved = load_frozen(experiment,MODELS[0],dataset)
    del saved
    old = prior['results']['instance_coverage']
    trained = current['evaluated']
    old_path = previous/'instance_coverage'
    new_path = compact/'small_extent'
    old_model,old_card = checked_model(package,old_path/'last.pt',old['development']['checkpoint_sha256'],
                                      inputs['previous']['epochs'])
    new_model,new_card = checked_model(package,new_path/'last.pt',trained['development']['result']['checkpoint_sha256'],
                                      inputs['compact']['epochs'])
    if old_card['weights_sha256']!=inputs['previous']['weights_sha256'] or new_card!=old_card:
        raise ValueError('两组轮廓必须来自相同模型配置')
    source = inputs['display']
    lut = source['display_luts'][source['arms'].index('contrast_stronger')]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*RADIUS+1,)*2)
    resources = Resources()

    def infer(path, record=None, part=None):
        with Image.open(path) as image:
            image = image.convert('L').point(lut)
        p = predict(base,image,config['config']['size'],'cuda')
        q = predict(old_model,image,old_card['config']['size'],'cuda')
        r = predict(new_model,image,new_card['config']['size'],'cuda')
        first = regions(p,kernel)
        original = components(first)
        if record is not None:
            original = [component for component in prepare(corpus/part/record['file'],record) if component.view==0]
            if not np.array_equal(as_mask(original),first):
                raise ValueError('原始候选几何不再可复现')
        return protect(original,components(regions(q,kernel)),p,extra=True)[0],p,q,r

    def batch(part,split,selected):
        data = SegmentationDataset(dataset,'AR',split)
        known = {row['uri']:row for row in data.rows}
        source_rows = corpus/(part+'.json')
        expected_path = guard/(part+'.json')
        if (book['rows_sha256'][part]!=digest(source_rows)
                or strong['reports'][part]['rows_sha256']!=digest(expected_path)):
            raise ValueError('原逐图结果指纹变化')
        base_ref = {row['uri']:row['arms']['replace_and_supported']['score'] for row in read(expected_path)}
        expected = {}
        for folder,report in ((old_path,old[part]),(new_path,trained[part]['result'])):
            source_path = (folder/'hold' if part=='hold' else folder)/'development-rows.json'
            if report['rows_sha256']!=digest(source_path):
                raise ValueError('受控训练结果身份变化')
            expected[folder.name] = {r['uri']:r['score'] for r in read(source_path)}
        rows = read(source_rows)
        subjects = {r['uri'] for r in rows}
        if (len(rows)!=(96 if part=='hold' else 276) or subjects!=base_ref.keys()
                or any(subjects!=value.keys() for value in expected.values())):
            raise ValueError('留出或开发图清单变化')
        output_rows = []
        for i,record in enumerate(rows,1):
            if (output/'PAUSE').exists():
                raise InterruptedError('已安全暂停替换复算')
            uri = record['uri']
            saved_path = output/part/f'{i:03}.json'
            cached = read(saved_path)
            if cached:
                if cached['protocol_sha256']!=identity or cached['uri']!=uri or set(cached['arms'])!={r.key for r in selected}:
                    raise ValueError('复算缓存与所选规则不一致')
                output_rows.append(cached)
            else:
                item = known[uri]
                ref = np.load(data.source(item['mask_uri']),allow_pickle=False)
                anchors,p,q,r = infer(data.source(uri),record,part)
                previous_score = pair_regions(as_mask(anchors),ref,'AR')
                if (previous_score!=base_ref[uri]
                        or pair_regions(regions(q,kernel),ref,'AR')!=expected[old_path.name][uri]
                        or pair_regions(regions(r,kernel),ref,'AR')!=expected[new_path.name][uri]):
                    raise ValueError('原始权重或保护轮廓推理未精确复现')
                fields = {'instance_coverage':q,'small_extent':r}
                proposals = replacement_cache(anchors,fields,np.maximum(p,q))
                small = {int(k) for k,v in item['mask_statistics']['pixels'].items() if int(k)>0 and v<SMALL}
                result = {'uri':uri,'date':item['date'],'baseline':previous_score,'small_ids':sorted(small),
                          'protocol_sha256':identity,'arms':{rule.key:case_score(previous_score,anchors,proposals,rule,ref,small)
                                                              for rule in selected}}
                atomic_json(saved_path,result)
                output_rows.append(result)
            if i%16==0 or i==len(rows):
                atomic_json(output/'progress.json',{'state':'running','stage':part,'pid':os.getpid(),
                                                     'processed':i,'total':len(rows),'resource':resources.sample(),
                                                     'updated_utc':now()})
        atomic_json(output/(part+'.json'),output_rows)
        return output_rows

    hold = batch('hold','train',rules)
    held = summarize(hold,rules)
    reference = totals([r['baseline'] for r in hold])
    picked = {name:choose(family,held,reference) for name,family in families.items()}
    selected = [rule for rule,_ in picked.values()]
    policies = {name:{'rule':rule.key,'hold_qualified':passed} for name,(rule,passed) in picked.items()}
    atomic_json(output/'hold-selection.json',{'results':held,'baseline':reference,'policies':policies})
    development = batch('development','validation',selected)
    developed = summarize(development,selected)
    baseline = totals([r['baseline'] for r in development])
    historic = []
    data = SegmentationDataset(dataset,'AR','validation')
    for row in read(archive/'quiet/rows.json'):
        source_path = data.source(row['uri'])
        if digest(source_path)!=row['image_sha256']:
            raise ValueError('历史筛查资料变化')
        anchors,p,q,r = infer(source_path)
        candidates = replacement_cache(anchors,{'instance_coverage':q,'small_extent':r},np.maximum(p,q))
        counts = {rule.key:len(replace(anchors,candidates,rule)[0]) for rule in selected}
        historic.append({'date':row['date'],'baseline':len(anchors),'counts':counts})
    quiet_count = sum(row['baseline']>0 for row in historic)
    if (len(historic)!=quiet['images'] or quiet_count!=strong['quiet_with_candidates']['replace_and_supported']
            or any(any(n!=r['baseline'] for n in r['counts'].values()) for r in historic)):
        raise ValueError('替换限定不能新增或删除历史筛查候选')
    atomic_json(output/'quiet.json',historic)
    passing = [r.key for r,held_ok in picked.values() if held_ok and gate(baseline,developed[r.key]['score'])]
    result = {'state':'completed','baseline':baseline,'held_baseline':reference,'hold':held,'policies':policies,
              'development':developed,'historical_quiet_with_candidates':quiet_count,
              'historical_quiet_count':len(historic),'passed':passing,
              'protocol_sha256':identity,'development_sha256':digest(output/'development.json'),
              'quiet_is_verified_negative':False,'test_accessed':False,'deployed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','experiment','previous','compact','corpus','archive','package','guard','output'):
        parser.add_argument('--'+key,required=True,type=Path)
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
