"""Check whether repeated unmatched development proposals describe the same structure."""
import argparse
from collections import defaultdict
from datetime import timedelta,timezone
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import map_coordinates

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import carrington_drift,inverse_disk,projected_disk
from .ar_hmi_registration import fits_field
from .ar_unmatched_recheck import previous_measurement
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .forecast_srs_availability import utc
from .hmi_source_audit import tai_utc
from .journal import read
from .runtime import digest,output_path


def check_projection(old,new,prior,current,seconds):
    hdr,reg,_=current
    earlier,earlier_reg,_=prior
    yy,xx=np.ogrid[:new.shape[0],:new.shape[1]]
    lat,lon,mu=inverse_disk(xx,yy,hdr,reg)
    px,py,visible=projected_disk(lat,lon+carrington_drift(lat,-seconds),earlier,earlier_reg)
    valid=(mu>0)&(visible>0)&np.isfinite(px)&np.isfinite(py)
    x,y=(np.where(valid,axis,-2.) for axis in (px,py))
    projected=map_coordinates(old.astype(np.uint8),(y,x),order=0,mode='constant',cval=0)>0
    shared=int((projected&new).sum())
    yy,xx=np.nonzero(new)
    return {'projected_iou':shared/max(1,int((projected|new).sum())),
            'current_overlap':shared/int(new.sum()),'field_comparison':previous_measurement(yy,xx,current,prior,seconds)}


def run(dataset,candidate,unmatched,physical,output):
    history=read(unmatched/'summary.json')
    native,ref=read(candidate/'summary.json'),read(candidate/'candidate.json')
    version=digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (history,native,ref))
            or history['rows_sha256']!=digest(unmatched/'rows.json') or native['rows_sha256']!=digest(candidate/'masks.json')
            or native['version_sha256']!=digest(candidate/'candidate.json') or ref['data_sha256']!=version):
        raise ValueError('逐图科研记录身份不一致')
    masks={r['uri']:r for r in read(candidate/'masks.json')}
    registration,_=training_pool(physical,version)
    files=registration['validation']
    dev={r['uri']:r for r in SegmentationDataset(dataset,'AR','validation').rows}
    subjects=defaultdict(list)
    for row in read(unmatched/'rows.json'):
        if row['status']!='priority_independent_review':
            continue
        assets=files[row['uri']]
        date=utc(dev[row['uri']]['time_utc']).astimezone(timezone.utc)
        geom=assets['folder']/assets['source']['filename']
        if digest(geom)!=assets['source']['sha256'] or digest(unmatched/row['asset'])!=row['asset_sha256']:
            raise ValueError('原始实测或复核截图指纹变化')
        _,hdr=fits_field(geom)
        if int(hdr['QUALITY'])!=0 or tai_utc(hdr['T_REC'])!=date:
            raise ValueError('使用的磁图不是固定开发观测')
        image=candidate/masks[row['uri']]['asset']
        if masks[row['uri']]['mask_sha256']!=digest(image):
            raise ValueError('原始预测像素不一致')
        with Image.open(image) as png:
            bit=np.asarray(png)==row['candidate']
        number=row['nearby_prior_srs'][0]['number']
        subjects[number].append((date,bit,(hdr,assets['registration'],validate_field(assets)),row))
    lanes=[]
    for number,track in sorted(subjects.items()):
        track.sort(key=lambda a:a[0])
        records=[]
        for index,(stamp,bit,raw,row) in enumerate(track):
            dest=output/'images'/f'{number}-{index+1}.png'
            payload=(unmatched/row['asset']).read_bytes()
            commit(dest,lambda f:f.write(payload))
            records.append({'uri':row['uri'],'stamp':stamp.isoformat(),'candidate':row['candidate'],
                            'raw_frame_sha256':files[row['uri']]['source']['sha256'],
                            'bulletin_sha256':row['bulletin_sha256'],'asset':dest.relative_to(output).as_posix(),
                            'asset_sha256':digest(dest)})
        links=[]
        for (t0,old,prior,_),(t1,new,current,_) in zip(track[:-1],track[1:],strict=True):
            if not timedelta(hours=18)<=t1-t0<=timedelta(hours=30):
                continue
            result=check_projection(old,new,prior,current,(t1-t0).total_seconds())
            links.append({'from':t0.isoformat(),'to':t1.isoformat(),**result})
        lanes.append({'short_noaa':number,'records':records,'links':links,
                      'status':'identity_and_boundary_review_pending','learning_allowed':False})
    if sum(len(item['records']) for item in lanes)!=5:
        raise ValueError('固定5个参考未覆盖候选需完整展示')
    page=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>未匹配磁区的逐日核查</title>',
          '<style>body{max-width:960px;margin:1rem auto;padding:12px;font:16px/1.65 system-ui;color:#153147}img{width:min(100%,900px);height:auto}article{border-top:1px solid #c2d0db;margin:12px 0;padding:10px;overflow-wrap:anywhere}</style>',
          '<h1>未匹配磁区的逐日核查</h1><p>按此前通报短编号整理。每个图组三列为原磁图、当天实测视向磁场、投影到当天的前一日磁场。黄色轮廓是模型候选。相同编号只提供核查线索，完整身份与边界继续复核。</p>']
    for lane in lanes:
        page.append(f"<article><h2>通报短编号 {lane['short_noaa']} · {len(lane['records'])} 张观测</h2>")
        for link in lane['links']:
            corr=link['field_comparison'].get('signed_correlation')
            co=f'{corr:.2f}' if corr is not None else '无法核对'
            page.append(f"<p>{link['from'][:10]} 到 {link['to'][:10]}，预测范围投影重合 IoU {link['projected_iou']:.1%}，磁场符号相关 {co}。</p>")
        for row in lane['records']:
            page.append(f"<h3>{escape(row['stamp'])}</h3><img src='{row['asset']}' alt='原始磁图、当日与前日实测磁场'>")
        page.append('</article>')
    webpage=output/'未匹配磁区逐日核查.html'
    commit(webpage,lambda f:f.write(('\n'.join(page)+'</html>').encode('utf-8')))
    atomic_json(output/'groups.json',lanes)
    report={'state':'completed','numbered_groups':len(lanes),'frames':5,'adjacent_projection_pairs':sum(len(g['links']) for g in lanes),
            'manual_boundary_required':True,'training_approved':0,'groups_sha256':digest(output/'groups.json'),
            'html_sha256':digest(webpage),
            'source_sha256':digest(unmatched/'summary.json'),'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','candidate','unmatched','physical','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
