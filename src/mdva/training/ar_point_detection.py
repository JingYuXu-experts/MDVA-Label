"""Evaluate one automatic location per proposed AR, using frozen training and development data."""
from pathlib import Path

import joblib
import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import find_objects
from sklearn.ensemble import HistGradientBoostingClassifier
from threadpoolctl import threadpool_limits

from .ar_island_identity import identity_map
from .ar_three_view_select import conflicts, prepare
from .datasets import SegmentationDataset
from .durable import atomic_json
from .journal import read
from .runtime import digest


ROOT = Path('out/recognition-improvement-20261118')
CORPUS = ROOT / 'ar-three-view-corpus-01'
OUT = ROOT / 'ar-point-detection-20261206'
DATA = Path('out/pretraining-20261112/dataset-ready')


def point(patch, y0, x0):
    y, x = np.nonzero(patch)
    i = np.argmin((y - y.mean()) ** 2 + (x - x.mean()) ** 2)
    return int(y[i] + y0), int(x[i] + x0)


def assess(points, ref):
    ids = [int(ref[y, x]) for y, x in points]
    found = sorted(set(ids) - {0})
    return dict(points=points, reference_at_point=ids, found=found,
                matched=len(found), unmatched=len(points)-len(found),
                missed=int(np.count_nonzero(np.unique(ref)))-len(found))


def score(rows):
    tp, fp, fn = (sum(row[k] for row in rows) for k in ('matched','unmatched','missed'))
    return dict(matched=tp, unmatched=fp, missed=fn, precision=tp/max(tp+fp,1),
                recall=tp/max(tp+fn,1), f1=2*tp/max(2*tp+fp+fn,1))


def load(part):
    data = SegmentationDataset(DATA,'AR','validation' if part=='development' else 'train')
    registry = {r['uri']:r for r in data.rows}
    for record in read(CORPUS/(part+'.json')):
        uri = record['uri']
        ref = np.load(data.source(registry[uri]['mask_uri']),allow_pickle=False)
        cases = prepare(CORPUS/part/record['file'],record)
        points = [point(c.patch,c.box[0],c.box[2]) for c in cases]
        yield uri, ref, cases, points, data


def select(cases, points, probs, threshold):
    selected = []
    for i in sorted(range(len(cases)),key=lambda i:-probs[i]):
        if probs[i] < threshold:
            break
        if all(not conflicts(cases[i],cases[j]) for j in selected):
            selected.append(i)
    return [points[i] for i in selected]


def grouped(uri, masks, guards, joins):
    item = masks[uri]
    path = ROOT/'ar-fragment-candidate-01'/item['asset']
    if digest(path)!=item['mask_sha256']:
        raise ValueError('候选掩膜指纹不一致')
    with Image.open(path) as im:
        raw = np.array(im)
    ids = identity_map(int(raw.max()),guards[uri]['accepted']+joins[uri]['added'])[raw]
    return [point(ids[b]==i,b[0].start,b[1].start)
            for i,b in enumerate(find_objects(ids),1) if b is not None]


def run():
    OUT.mkdir(exist_ok=True)
    meta = read(CORPUS/'summary.json')
    for name, sha in meta['rows_sha256'].items():
        if digest(CORPUS/(name+'.json')) != sha:
            raise ValueError('候选清单变化')
    partitions = [{r['uri'] for r in read(CORPUS/(s+'.json'))} for s in ('fit','hold','development')]
    if sum(map(len,partitions)) != len(set.union(*partitions)):
        raise ValueError('样本交叠')
    x, y = [], []
    for _,ref,cases,points,_ in load('fit'):
        x.extend(c.features for c in cases)
        y.extend(bool(ref[p]) for p in points)
    model = HistGradientBoostingClassifier(max_iter=70,max_leaf_nodes=12,l2_regularization=2,
                                          random_state=2026,early_stopping=False).fit(x,y)
    joblib.dump(model,OUT/'location-ranker.joblib')
    thresholds = (.25,.4,.55,.7,.85)
    hold = {t:[] for t in thresholds}
    for _,ref,cases,points,_ in load('hold'):
        probs = model.predict_proba([c.features for c in cases])[:,1] if cases else []
        for t in thresholds:
            hold[t].append(assess(select(cases,points,probs,t),ref))
    sweep = {t:score(rows) for t,rows in hold.items()}
    t = max(thresholds,key=lambda t:(sweep[t]['f1'],sweep[t]['recall']))
    atomic_json(OUT/'selection.json',dict(threshold=t,hold=sweep,model_sha256=digest(OUT/'location-ranker.joblib'),
                                          criterion='highest point F1, tie by recall',code_sha256=digest(__file__)))
    def index(path):
        return {r['uri']:r for r in read(ROOT/path)}
    masks=index('ar-fragment-candidate-01/masks.json')
    guards=index('ar-sharp-guard-development-01/rows.json')
    joins=index('ar-sharp-neighbor-joins-01/development.json')
    rows=[]
    for uri,ref,cases,points,data in load('development'):
        probs=model.predict_proba([c.features for c in cases])[:,1] if cases else []
        arms = dict(single=[p for p,c in zip(points,cases) if c.view==0],
                    grouped=grouped(uri,masks,guards,joins),
                    ranked=select(cases,points,probs,t))
        rows.append(dict(uri=uri,**{k:assess(v,ref) for k,v in arms.items()}))
        before=set(rows[-1]['grouped']['found'])
        after=set(rows[-1]['ranked']['found'])
        for tag,changes in [('gained',after-before),('lost',before-after)]:
            path=OUT/(tag+'.png')
            if changes and not path.exists():
                with Image.open(data.source(uri)) as image:
                    rgb=np.array(image.convert('RGB'))
                from scipy.ndimage import binary_erosion
                mask=np.isin(ref,list(changes))
                rgb[mask & ~binary_erosion(mask)]=[30,255,120]
                panel=Image.fromarray(rgb)
                draw=ImageDraw.Draw(panel)
                for key,color,size in [('grouped','cyan',9),('ranked','orange',5)]:
                    for py,px in arms[key]:
                        draw.ellipse((px-size,py-size,px+size,py+size),outline=color,width=2)
                panel.save(path)
                atomic_json(path.with_suffix('.json'),dict(uri=uri,ids=sorted(changes)))
    atomic_json(OUT/'development.json',rows)
    summary={k:score([r[k] for r in rows]) for k in ('single','grouped','ranked')}
    for key,other in [('gained','grouped'),('lost','ranked')]:
        a,b=('ranked','grouped') if key=='gained' else ('grouped','ranked')
        summary[key]=sum(len(set(r[a]['found'])-set(r[b]['found'])) for r in rows)
    atomic_json(OUT/'summary.json',dict(images=len(rows),threshold=t,**summary))
    print(summary,flush=True)


if __name__=='__main__':
    with threadpool_limits(limits=2):
        run()

