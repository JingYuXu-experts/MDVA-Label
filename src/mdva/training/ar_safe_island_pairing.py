"""Learn whether to group AR pieces from training-only before/after outcomes."""
import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from .ar_fragment_residuals import overlap_table
from .ar_island_identity import evaluate,evaluate_groups,pair_features
from .ar_protected_merge import gate,matched_ids
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .journal import read
from .recognition_approximate_audit import totals
from .runtime import digest,output_path


THRESHOLDS=(.40,.50,.60,.70,.80,.90,.95)


def features_with_context(edges):
    neighboring={}
    for edge in edges:
        for i in edge['ids']:
            neighboring.setdefault(i,[]).append(edge['features'][0])
    for edge in edges:
        a,b=edge['ids']
        base=edge['features']
        alternatives=[]
        for i in (a,b):
            others=neighboring[i].copy()
            others.remove(base[0])
            alternatives.append(min(others,default=np.log1p(96.))-base[0])
        yield {**edge,'features':base+sorted(alternatives)+[
            min(len(neighboring[a]),len(neighboring[b])),max(len(neighboring[a]),len(neighboring[b]))]}


def examples(items,utility_only):
    for row in items:
        table=row['table']
        old=matched_ids(table['baseline'])
        owners=[next((n for n,h in enumerate(c['hits']) if h*2>c['area']),None) for c in table['candidates']]
        for edge in row['edges']:
            a,b=(owners[i-1] for i in edge['ids'])
            combined=evaluate_groups(table,[edge['ids']])
            new=matched_ids(combined)
            if old-new or (a is not None and b is not None and a!=b):
                yield edge['features'],0
            elif new-old or (not utility_only and a is not None and a==b):
                yield edge['features'],1
            elif a is not None and b is not None:
                yield edge['features'],0


def learn(items,utility_only):
    x,y=zip(*examples(items,utility_only),strict=True)
    counter=Counter(y)
    if min(counter.values())<10 or len(counter)!=2:
        return None
    standard=StandardScaler().fit(x)
    model=LogisticRegression(C=.2,random_state=17,max_iter=1000).fit(standard.transform(x),y)
    return {'counts':dict(counter),'mean':standard.mean_.tolist(),'scale':standard.scale_.tolist(),
            'weights':model.coef_[0].tolist(),'bias':float(model.intercept_[0])}


def source_items(folder,part,n,sha):
    paths=sorted((folder/part).glob('*.json'))
    rows=[read(p) for p in paths]
    if len(rows)!=n or len({r['uri'] for r in rows})!=n or any(r['protocol_sha256']!=sha for r in rows):
        raise ValueError('训练归组特征记录不完整')
    return [{**r,'edges':list(features_with_context(r['edges']))} for r in rows]


def run(dataset,candidate,transfer,prior,output):
    version,receipt=read(candidate/'candidate.json'),read(candidate/'summary.json')
    trial,source=read(transfer/'summary.json'),read(prior/'summary.json')
    book=read(prior/'protocol.json')
    if (any(r['test_accessed'] for r in (receipt,version,trial,source,book))
            or version['data_sha256']!=digest(dataset/'manifest-hashes.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json')
            or receipt['version_sha256']!=digest(candidate/'candidate.json')
            or trial['development_sha256']!=digest(transfer/'development.json')
            or source['protocol_sha256']!=digest(prior/'protocol.json')
            or book['source_sha256']!=receipt['version_sha256']
            or version['source_sha256']!=digest(transfer/'summary.json')):
        raise ValueError('该实验需要同一冻结版本和配对学习来源')
    fit,hold=[source_items(prior,part,n,source['protocol_sha256']) for part,n in [('fit',384),('hold',96)]]
    plan={'code_sha256':digest(__file__),'prior_sha256':digest(prior/'summary.json'),
          'original_candidate_sha256':receipt['version_sha256'],'thresholds':list(THRESHOLDS),
          'rules':['preserve_matches','recover_only'],'test_accessed':False,'deployed':False}
    path=output/'protocol.json'
    if path.exists() and read(path)!=plan:
        raise ValueError('归组对照协议变化')
    atomic_json(path,plan)
    held=totals([r['table']['baseline'] for r in hold])
    arms={}
    for name in plan['rules']:
        model=learn(fit,name=='recover_only')
        options={str(c):evaluate(hold,model,c)[0] for c in THRESHOLDS} if model else {}
        choices=[(s['score']['unmatched_references'],s['score']['unmatched'],-float(c),c)
                 for c,s in options.items() if s['joins'] and not s['lost'] and s['score']['unmatched']<=held['unmatched']]
        arms[name]={'model':model,'threshold':min(choices)[-1] if choices else None,'hold':options}
    atomic_json(output/'hold-selection.json',arms)
    selected={k:v for k,v in arms.items() if v['threshold'] is not None}
    expected={r['uri']:r['arms']['with_short_fallback']['score'] for r in read(transfer/'development.json')}
    baseline=totals(list(expected.values()))
    if selected:
        dev=SegmentationDataset(dataset,'AR','validation')
        index={r['uri']:r for r in dev.rows}
        data=[]
        for entry in read(candidate/'masks.json'):
            uri=entry['uri']
            src=candidate/entry['asset']
            if digest(src)!=entry['mask_sha256']:
                raise ValueError('原始候选像素变化')
            with Image.open(src) as img:
                native=np.array(img)
            with Image.open(dev.source(uri)) as img:
                edges=list(features_with_context(pair_features(native,np.asarray(img.convert('L')))))
            reference=np.load(dev.source(index[uri]['mask_uri']),allow_pickle=False)
            table=overlap_table(native,reference,expected[uri])
            if evaluate_groups(table,[])!=expected[uri]:
                raise ValueError('开发逐图对照未复现')
            data.append({'uri':uri,'table':table,'edges':edges})
        if len(data)!=276 or {r['uri'] for r in data}!=set(index):
            raise ValueError('评估范围变化')
        for name,arm in selected.items():
            stats,rows=evaluate(data,arm['model'],float(arm['threshold']))
            arm['development']=stats
            arm['passes_gate']=not stats['lost'] and gate(baseline,stats['score'])
            atomic_json(output/(name+'-development.json'),rows)
    result={'state':'completed','arms':arms,'hold_baseline':held,'development_baseline':baseline,
            'test_accessed':False,'deployed':False,'passed':[k for k,v in arms.items() if v.get('passes_gate')],
            'protocol_sha256':digest(path)}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','transfer','prior','output'):
        p.add_argument('--'+name,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    result=run(**vars(args))
    print({k:{'threshold':a['threshold'],'development':a.get('development')} for k,a in result['arms'].items()},flush=True)
