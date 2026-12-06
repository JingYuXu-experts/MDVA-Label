"""Prioritize unmatched AR candidates using observed magnetic persistence and earlier bulletins."""
import argparse
from collections import Counter
from datetime import datetime,timedelta
from functools import lru_cache
from html import escape
from pathlib import Path

import numpy as np
from PIL import Image,ImageDraw
from scipy.ndimage import binary_erosion,map_coordinates

from .ar_candidate_field_evidence import training_pool
from .ar_hmi_candidate_neighbors import inverse_disk,projected_disk,carrington_drift,compare_fields,panel
from .ar_hmi_registration import fits_field
from .ar_srs_geometry_audit import load_coordinates,MAX_PIXEL_DISTANCE
from .ar_training_coverage import validate_field
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .forecast_srs_availability import ARCHIVE,lookup_day,parse_srs,utc
from .hmi_source_audit import tai_utc
from .journal import read
from .runtime import digest,output_path


def sample_previous(y,x,current,previous,seconds):
    hdr,reg,_ = current
    old,old_reg,old_field = previous
    lat,lon,visible = inverse_disk(x,y,hdr,reg)
    u,v,v0 = projected_disk(lat,lon+carrington_drift(lat,-seconds),old,old_reg)
    valid = (visible>0)&(v0>0)&np.isfinite(u)&np.isfinite(v)
    coords = np.where(valid,v,-2),np.where(valid,u,-2)
    before = map_coordinates(old_field,coords,order=1,mode='constant',cval=np.nan)
    return before,valid


def previous_measurement(y,x,current,previous,seconds):
    before,valid = sample_previous(y,x,current,previous,seconds)
    return compare_fields(current[2][y,x],before,valid)


def illustrate(image_path,mask,i,point,current,previous,seconds,path):
    cy,cx = np.nonzero(mask==i)
    top,bottom=max(0,int(cy.min())-25),min(1024,int(cy.max())+26)
    left,right=max(0,int(cx.min())-25),min(1024,int(cx.max())+26)
    box=np.s_[top:bottom,left:right]
    y,x=np.mgrid[top:bottom,left:right]
    before,valid=sample_previous(y,x,current,previous,seconds)
    with Image.open(image_path) as source:
        gray=source.convert('RGB').crop((left,top,right,bottom))
    cut=mask[box]==i
    edge=cut&~binary_erosion(cut)
    sheet=Image.new('RGB',(3*gray.width,gray.height))
    for k,pic in enumerate((gray,panel(current[2][box]),panel(np.where(valid,before,np.nan)))):
        pixels=np.array(pic)
        pixels[edge]=[255,195,77]
        layer=Image.fromarray(pixels)
        if k==0:
            px,py=point[0]-left,point[1]-top
            ImageDraw.Draw(layer).ellipse((px-3,py-3,px+3,py+3),outline='#44d5ff',width=2)
        sheet.paste(layer,(k*gray.width,0))
    commit(path,lambda f:sheet.resize((2*sheet.width,2*sheet.height),Image.Resampling.NEAREST).save(f,format='PNG'))


def classify(gain,evidence,points,registered):
    if gain is None or gain<50 or (evidence.get('signed_correlation') or 0)<.60:
        return 'pending_review'
    if len(points)!=1:
        return 'persistent_field_pending_identity'
    if points[0]['number'] in registered:
        return 'check_extent_of_known_region'
    return 'priority_independent_review'


def run(dataset,candidate,physical,magnetic,residuals,bulletins,output):
    source = read(magnetic/'summary.json')
    receipt = read(candidate/'summary.json')
    errors = read(residuals/'summary.json')
    manifest = digest(dataset/'manifest-hashes.json')
    if (any(r['test_accessed'] for r in (source,errors,receipt)) or source['cases_sha256']!=digest(magnetic/'cases.json')
            or receipt['rows_sha256']!=digest(candidate/'masks.json') or errors['version_sha256']!=receipt['version_sha256']
            or errors['rows_sha256']!=digest(residuals/'rows.json') or read(candidate/'candidate.json')['data_sha256']!=manifest):
        raise ValueError('候选资料和漏检记录未对齐')
    dev = SegmentationDataset(dataset,'AR','validation')
    data = {r['uri']:r for r in dev.rows}
    dates = {u:utc(r['time_utc']) for u,r in data.items()}
    masks = {r['uri']:r for r in read(candidate/'masks.json')}
    notes = {(r['uri'],r['candidate']):r for r in read(magnetic/'cases.json')['unmatched_zero_overlap']}
    pools,sources = training_pool(physical,manifest)
    if sources!=source['source_receipts']:
        raise ValueError('历史磁图归档身份变化')
    catalog = pools['validation']

    @lru_cache(2)
    def frame(uri):
        r = catalog[uri]
        path = r['folder']/r['source']['filename']
        if digest(path)!=r['source']['sha256']:
            raise ValueError('磁图指纹变化')
        _,header = fits_field(path)
        if int(header['QUALITY'])!=0 or tai_utc(header['T_REC'])!=dates[uri]:
            raise ValueError('磁图资料与观测时间不一致')
        return header,r['registration'],validate_field(r)

    rows = []
    for one in read(residuals/'rows.json'):
        uri = one['uri']
        targets = [r for r in one['unmatched'] if r['category']=='no_reference_overlap']
        if not targets:
            continue
        path = candidate/masks[uri]['asset']
        if digest(path)!=masks[uri]['mask_sha256']:
            raise ValueError('候选范围改变')
        with Image.open(path) as image:
            native = np.asarray(image)
        stamp = dates[uri]
        earlier = [u for u,t in dates.items() if timedelta(hours=18)<=stamp-t<=timedelta(hours=30)]
        day = lookup_day(stamp)
        filename = day.strftime('%Y%m%dSRS.txt')
        bulletin = next((d/filename for d in bulletins if (d/filename).is_file()),None)
        points,sha = {},None
        bulletin_state = 'missing_cached_bulletin' if not bulletin else 'missing_registered_field'
        if bulletin and uri in catalog:
            sha = digest(bulletin)
            metadata = read(bulletin.with_suffix('.source.json'))
            if metadata['sha256']!=sha or metadata['url']!=f'{ARCHIVE}/{day:%Y/%m}/{filename}':
                raise ValueError('通报来源或摘要不符')
            raw = bulletin.read_bytes()
            hdr,reg,_ = frame(uri)
            try:
                report = parse_srs(raw,day,retain_beyond_limb=True)
            except ValueError as exc:
                bulletin_state = str(exc)
            else:
                report['visible_regions'] = [r for r in report['visible_regions'] if abs(r['longitude_west_deg'])<=90]
                if report['corrected_marker'] or utc(report['issued_utc'])>stamp:
                    bulletin_state = 'unverified_issue_or_correction'
                else:
                    points = load_coordinates(raw,report,stamp,hdr,reg)
                    bulletin_state = 'verified_prior_report'
        for target in targets:
            i = target['id']
            y,x = np.nonzero(native==i)
            distances = [(int(number),float(np.hypot(y-py,x-px).min())) for number,(px,py) in points.items()]
            nearby = [{'number':n,'pixel_distance':dist} for n,dist in distances if dist<=MAX_PIXEL_DISTANCE]
            prior = {'state':'no_registered_pair'}
            if len(earlier)==1 and uri in catalog and earlier[0] in catalog:
                u = earlier[0]
                prior = previous_measurement(y,x,frame(uri),frame(u),(stamp-dates[u]).total_seconds())
            gain = notes[(uri,i)].get('local_p95_gain_gauss')
            row = {'uri':uri,'candidate':i,'prior_uri':earlier[0] if len(earlier)==1 else None,
                   'gain_gauss':gain,'prior_field':prior,'nearby_prior_srs':nearby,'bulletin_sha256':sha,'bulletin_state':bulletin_state,
                   'status':classify(gain,prior,nearby,{n%10000 for n in data[uri]['noaa_ids'] if isinstance(n,int) and n>0})}
            if row['status']=='priority_independent_review':
                u=earlier[0]
                asset=output/'images'/f'{len(rows)+1:03}.png'
                illustrate(dev.source(uri),native,i,points[nearby[0]['number']],frame(uri),frame(u),
                           (stamp-dates[u]).total_seconds(),asset)
                row.update(asset=asset.relative_to(output).as_posix(),asset_sha256=digest(asset))
            rows.append(row)
    if len(rows)!=len(notes):
        raise ValueError('候选复核条数不一致')
    atomic_json(output/'rows.json',rows)
    page=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>未标区域交叉复核</title>',
          '<style>body{max-width:940px;margin:2rem auto;padding:0 1rem;font:17px/1.65 system-ui;color:#193349}article{border-top:1px solid #94a9b6}img{max-width:100%;height:auto;background:#102030}small{overflow-wrap:anywhere}</style>',
          '<h1>未标区域交叉复核</h1><p>每行依次为原始磁图、当天实测视向磁场、按太阳自转投影到当天坐标的前日磁场。黄色轮廓为候选，蓝色圆点为此前 NOAA 通报的位置。磁场红蓝表示相反符号，颜色在 ±250 G 截断。下列候选与公开标注无像素重合，活动区身份和边界仍需独立核定。</p>']
    for r in rows:
        if r.get('asset'):
            number=r['nearby_prior_srs'][0]['number']
            page.append(f"<article><h2>{dates[r['uri']].date()} UTC · 候选 {r['candidate']}</h2>"
                        f"<img src='{r['asset']}' alt='原磁图及两天磁场对照'><p>邻近通报短编号 {number}，两次磁场相关系数 {r['prior_field']['signed_correlation']:.2f}，"
                        f"候选内相对周围的磁场强度差 {r['gain_gauss']:.0f} G。</p><small>{escape(r['uri'])}</small></article>")
    commit(output/'未标区域交叉复核.html',lambda f:f.write(('\n'.join(page)+'</html>').encode('utf-8')))
    result = {'state':'completed','candidates':len(rows),'states':dict(Counter(r['status'] for r in rows)),
              'paired_field_measured':sum(r['prior_field']['state']=='measured' for r in rows),
              'with_prior_bulletin':sum(r['bulletin_state']=='verified_prior_report' for r in rows),
              'bulletin_states':dict(Counter(r['bulletin_state'] for r in rows)),
              'code_sha256':digest(__file__),'source_sha256':digest(magnetic/'summary.json'),'rows_sha256':digest(output/'rows.json'),
              'new_confirmed_reference':0,'verified_negatives':0,'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','candidate','physical','magnetic','residuals','output'):
        p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--bulletins',type=Path,nargs='+',required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
