"""Prepare and stage independent, partial AR outlines without touching model datasets."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import re

import numpy as np
from PIL import Image,ImageDraw

from .ar_hmi_candidate_neighbors import panel
from .ar_hmi_registration import SIZE,sample
from .ar_new_reference_intake import REGISTRATION,render
from .ar_new_reference_pairs import load_observation
from .datasets import read_frozen
from .durable import atomic_json,commit
from .journal import read
from .runtime import digest,now,output_path


PAGE=Path(__file__).with_name('ar_reference_review.html')
SCHEMA='mdva-ar-outline-review-v1'
QA_PREFIX='qa-'


def record(folder):
    info=read(folder/'summary.json')
    file=folder/'rows.json'
    if (info['state']!='completed' or info['test_accessed'] or info['rows_sha256']!=digest(file)):
        raise ValueError('必须沿用已核验的来源和观测收据')
    return read(file)


def observation_key(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()


def build(dataset,intake,pairs,sharp,overlap,blind,priority,archives,output):
    source=record(intake)
    pair_rows={(r['date'],r['noaa']):r for r in record(pairs)}
    shapes={(r['noaa'],r['proposal_sha256']):r for r in record(sharp)}
    duplicates={(r['noaa'],r['proposal_sha256']):r for r in record(overlap)}
    if read(pairs/'summary.json')['intake_sha256']!=digest(intake/'summary.json'):
        raise ValueError('相邻观测与当前候选不属于同一次采集')
    focus=read(priority)['highest_priority_boundary_review']
    blind_manifest=read(blind)
    protected_dates={r['date_utc'] for key in ('quiet_review_rows','positive_review_rows') for r in blind_manifest[key]}
    excluded=set()
    for item in read_frozen(dataset,'segmentation-ready.jsonl'):
        if item['category']!='AR':
            continue
        excluded.update(n for n in item['noaa_ids'] if n is not None)
        if item['split']!='train':
            protected_dates.add(item['date'])
    plan={'code_sha256':digest(__file__),'page_sha256':digest(PAGE),
          'inventory_sha256':digest(dataset/'manifest-hashes.json'),'blind_sha256':digest(blind),
          'files':{root.name:digest(root/'summary.json') for root in (intake,pairs,sharp,overlap)},
          'priority_sha256':digest(priority),'test_accessed':False}
    if (output/'protocol.json').exists() and read(output/'protocol.json')!=plan:
        raise ValueError('已有目录的复核资料版本不同')
    atomic_json(output/'protocol.json',plan)
    frames=[]
    y,x=np.mgrid[:SIZE,:SIZE]
    for row in sorted(source,key=lambda r:(r['noaa'] not in focus,r['noaa'],r['date'])):
        number=row['noaa']
        if number in excluded:
            raise ValueError('候选编号与现有划分相重叠')
        for obs in row['observations']:
            if obs['state']!='proposal_for_review':
                continue
            raw,header,grid,stamp=load_observation(archives,obs)
            utc=stamp.astimezone(timezone.utc)
            if utc.date().isoformat() in protected_dates or observation_key(obs['source_time'])!=utc.isoformat():
                raise ValueError('受保护日期或原始帧观测时间不一致')
            sid=f"AR{number}-{utc:%Y%m%dT%H%M%SZ}"
            local=output/'observations'/sid
            field=sample(raw,grid,REGISTRATION['orientation'],REGISTRATION['adjustment_xy_scale'],x,y)
            gray=Image.fromarray(render(field))
            assets={}
            for label,picture in (('magnetogram',gray),('signed',panel(field))):
                dst=local/f'{label}.png'
                commit(dst,lambda stream:picture.save(stream,format='PNG'))
                assets[label]={'path':dst.relative_to(output).as_posix(),'sha256':digest(dst)}
            coverage=local/'valid.png'
            commit(coverage,lambda stream:Image.fromarray((np.isfinite(field)*255).astype(np.uint8)).save(stream,format='PNG'))
            assets['valid']={'path':coverage.relative_to(output).as_posix(),'sha256':digest(coverage)}
            shared=shapes.get((number,obs['proposal_sha256']),{})
            earlier=duplicates.get((number,obs['proposal_sha256']),{})
            temporal=pair_rows[(row['date'],number)]
            frames.append({'id':sid,'noaa':number,'utc':utc.isoformat(),'observation_group':row['date'],
                           'focus':number in focus,'center_xy':obs['center_xy'],'assets':assets,
                           'source':obs['source'],'notice_sha256':row['source_sha256'],
                           'image_shape':[SIZE,SIZE],
                           'later_reference_state':temporal['state'],
                           'temporal_signed_correlation':temporal.get('signed_los_correlation'),
                           'earlier_reference_state':earlier.get('state','not_checked'),
                           'sharp_state':shared.get('state','not_checked'),
                           'sharp_noaa':shared.get('best_patch',{}).get('noaa_in_harp',[]),
                           'training_approved':False})
    if len(frames)!=35 or len(set(r['id'] for r in frames))!=len(frames):
        raise ValueError('复核包需要全部35张已核验磁图')
    book={'schema':SCHEMA,'protocol_sha256':digest(output/'protocol.json'),'frames':frames,
          'test_accessed':False,'role':'training_reference_review'}
    index=output/'catalog.json'
    atomic_json(index,book)
    catalog_sha=digest(index)
    encoded=json.dumps({**book,'catalog_sha256':catalog_sha},ensure_ascii=False).replace('<','\\u003c')
    html=PAGE.read_text(encoding='utf-8').replace('/* CATALOG */',encoded,1)
    page=output/'活动区边界复核.html'
    commit(page,lambda stream:stream.write(html.encode('utf-8')))
    report={'state':'awaiting_independent_review','frames':len(frames),'groups':len({r['noaa'] for r in frames}),
            'priority_frames':sum(r['focus'] for r in frames),'approved_training_references':0,
            'catalog_sha256':catalog_sha,'html_sha256':digest(page),'test_accessed':False,'updated_utc':now()}
    atomic_json(output/'summary.json',report)
    return report


def polygon_mask(polygons,shape):
    if (not isinstance(polygons,list) or not 1<=len(polygons)<=80
            or sum(len(p) if isinstance(p,list) else 0 for p in polygons)>2000):
        raise ValueError('请提供一个或多个有效轮廓')
    canvas=Image.new('1',(shape[1],shape[0]))
    drawer=ImageDraw.Draw(canvas)
    for points in polygons:
        if (not isinstance(points,list) or len(points)<3 or any(
                not isinstance(p,list) or len(p)!=2 or any(type(v) is not int for v in p)
                or not (0<=p[0]<shape[1] and 0<=p[1]<shape[0]) for p in points)):
            raise ValueError('轮廓顶点必须落在磁图的原生网格')
        if len({tuple(p) for p in points})<3 or sum(
                a[0]*b[1]-b[0]*a[1] for a,b in zip(points,points[1:]+points[:1],strict=True))==0:
            raise ValueError('轮廓没有可记录的面积')
        drawer.polygon([tuple(p) for p in points],fill=1)
    return np.asarray(canvas,dtype=bool)


def checked_asset(packet,row,kind):
    item=row['assets'][kind]
    path=(packet/item['path']).resolve()
    if not path.is_relative_to(packet.resolve()) or digest(path)!=item['sha256']:
        raise ValueError('复核所用磁图图片指纹不一致')
    return path


def stage(packet,submission,output):
    catalog=packet/'catalog.json'
    book=read(catalog)
    if submission.stat().st_size>4*1024**2:
        raise ValueError('复核文件过大')
    review=read(submission)
    if not isinstance(review,dict):
        raise ValueError('复核文件格式不正确')
    identity=review.get('reviewer','')
    if (book['test_accessed'] or book['role']!='training_reference_review' or review.get('schema')!=SCHEMA
            or review.get('catalog_sha256')!=digest(catalog)
            or read(packet/'summary.json')['catalog_sha256']!=digest(catalog)
            or not isinstance(identity,str) or not 2<=len(identity.strip())<=80):
        raise ValueError('无法核对复核人和原始资料版本')
    candidates={row['id']:row for row in book['frames']}
    seen=set()
    entries=review.get('decisions')
    if not isinstance(entries,list) or not 1<=len(entries)<=len(candidates):
        raise ValueError('复核文件需要至少一条记录')
    queued=[]
    for item in entries:
        if not isinstance(item,dict):
            raise ValueError('复核条目格式不正确')
        sid=item.get('id')
        if not isinstance(sid,str) or not re.fullmatch(r'AR\d{5}-\d{8}T\d{6}Z',sid) or sid not in candidates or sid in seen:
            raise ValueError('存在未知或重复磁图')
        seen.add(sid)
        row=candidates[sid]
        if item.get('image_sha256')!=row['assets']['magnetogram']['sha256']:
            raise ValueError('轮廓对应的观测图片不同')
        photo=checked_asset(packet,row,'magnetogram')
        decision=item.get('decision')
        if decision not in ('outline','uncertain','exclude') or not isinstance(item.get('note'),str) or len(item['note'])>2000:
            raise ValueError('复核结论或备注格式错误')
        if decision=='outline':
            if item.get('identity_confirmed') is not True:
                raise ValueError('记录轮廓前需核对 NOAA 归属')
            mask=polygon_mask(item.get('polygons'),row['image_shape'])
            with Image.open(checked_asset(packet,row,'valid')) as image:
                valid=np.asarray(image)>0
            if mask.sum()<3 or mask.shape!=valid.shape or np.any(mask&~valid):
                raise ValueError('轮廓为空或落在无实测数据的位置')
        else:
            if item.get('polygons') or not item['note'].strip():
                raise ValueError('待定或排除的记录需要理由，不能提交训练轮廓')
            mask=None
        queued.append((row,item,photo,mask))
    processed=[]
    submission_sha=digest(submission)
    review_dir=output/submission_sha
    for row,item,photo,mask in queued:
        payload={'id':row['id'],'noaa':row['noaa'],'utc':row['utc'],'decision':item['decision'],
                 'image_sha256':digest(photo),'raw_sha256':row['source']['sha256'],'note':item['note'],
                 'scope':'partial_outline_review','outside_mask_unknown':True,'training_approved':False}
        if mask is not None:
            dest=review_dir/f"{row['id']}.npy"
            commit(dest,lambda stream:np.save(stream,mask.astype(np.uint16),allow_pickle=False))
            payload.update(mask_sha256=digest(dest),mask=dest.name,area=int(mask.sum()))
        processed.append(payload)
    state='qa_import' if identity.strip().lower().startswith(QA_PREFIX) else 'staged_review'
    receipt={'state':state,'reviewer_declared':identity.strip(),'catalog_sha256':digest(catalog),
             'submission_sha256':submission_sha,'entries':processed,'approved_training_references':0,'test_accessed':False}
    atomic_json(review_dir/'summary.json',receipt)
    return {'entries':len(processed),'outlines':sum('mask' in x for x in processed),'state':state,'receipt':str(review_dir/'summary.json')}


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    sub=cli.add_subparsers(dest='command',required=True)
    create=sub.add_parser('build')
    for name in ('dataset','intake','pairs','sharp','overlap','blind','priority','output'):
        create.add_argument('--'+name,type=Path,required=True)
    create.add_argument('--archives',type=Path,nargs='+',required=True)
    ingest=sub.add_parser('stage')
    for name in ('packet','submission','output','dataset'):
        ingest.add_argument('--'+name,type=Path,required=True)
    args=vars(cli.parse_args())
    command=args.pop('command')
    args['output']=output_path(args['output'],args['dataset'])
    if command=='stage':
        args.pop('dataset')
    print((build if command=='build' else stage)(**args),flush=True)
