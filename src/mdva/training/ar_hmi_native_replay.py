"""Evaluate the public full-resolution HMI archive on frozen development images."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from urllib.parse import urlencode
import warnings

import cv2
import numpy as np
from scipy.ndimage import zoom
import torch
from mdva.web.historical_hmi import fetch_native_magnetogram, fetch_native_record

from . import ar_fits_display_bridge as bridge
from .aia_source_probe import ones_sum
from .ar_fits_limb_replay import finite_render, render_actions
from .ar_hmi_registration import fits_field, sample, source_grid
from .datasets import SegmentationDataset
from .durable import atomic_json, commit
from .hmi_source_audit import tai_utc
from .inference import load_model
from .journal import read
from .recognition_approximate_audit import pair_regions, totals
from .runtime import digest, now, output_path


RECORD_HOST = 'http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_info'
FILE_HOST = 'https://jsoc1.stanford.edu'
FILE_PATH = re.compile(r'/SUM[0-9]+/D[0-9]+/S[0-9]+/magnetogram\.fits')
KEYS = ('T_REC','T_OBS','QUALITY','CRPIX1','CRPIX2','CDELT1','CDELT2','RSUN_OBS',
        'CRVAL1','CRVAL2','CROTA2','BUNIT','CTYPE1','CTYPE2','CUNIT1','CUNIT2')
MODES = ('jpg','hourly1k','native_wcs','author_example')


def native_record(nominal):
    if not re.fullmatch(r'20\d{6}_\d{6}',nominal):
        raise ValueError('未登记的输入观测时刻')
    time = f'{nominal[:4]}.{nominal[4:6]}.{nominal[6:8]}_{nominal[9:11]}:{nominal[11:13]}:{nominal[13:]}_TAI'
    query = urlencode({'op':'rs_list','ds':f'hmi.M_720s[{time}]','key':','.join(KEYS),'seg':'magnetogram'})
    payload = fetch_native_record(query)
    reply = json.loads(payload)
    if reply['status']!=0 or reply['count']!=1 or len(reply['segments'])!=1:
        raise ValueError('JSOC未返回唯一原生磁图')
    keywords = {row['name']:row['values'][0] for row in reply['keywords']}
    segment = reply['segments'][0]
    path = segment['values'][0]
    if (segment['dims']!=['4096x4096'] or segment['name']!='magnetogram' or not FILE_PATH.fullmatch(path)
            or keywords['T_REC']!=time or int(keywords['QUALITY'],16)!=0
            or abs((tai_utc(keywords['T_OBS'])-tai_utc(time)).total_seconds())>60):
        raise ValueError('原生磁图网格或时间质量不满足')
    return {'keywords':keywords,'time':time,'url':FILE_HOST+path,'metadata_payload':reply,
            'metadata_url':RECORD_HOST+'?'+query}


def get_record(pair, destination):
    folder = destination/'native'/pair['source']['nominal_tai']
    receipt = folder/'receipt.json'
    path = folder/'magnetogram.fits'
    found = read(receipt)
    if found is not None:
        if digest(path)!=found['sha256'] or found['uri']!=pair['uri']:
            raise ValueError('缓存原生图与已冻结来源变化')
        return found,path
    found = native_record(pair['source']['nominal_tai'])
    raw = fetch_native_magnetogram(found['url'])
    commit(path,lambda stream:stream.write(raw))
    found.update(uri=pair['uri'],sha256=digest(path),size=len(raw),received_utc=now())
    atomic_json(receipt,found)
    return found,path


def read_native(path):
    from astropy.io import fits

    raw = path.read_bytes()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', category=Warning)
        with fits.open(path,disable_image_compression=True,memmap=False) as hdus:
            checks = []
            for hdu in hdus:
                if 'CHECKSUM' in hdu.header:
                    offsets = hdu.fileinfo()
                    checks.append(ones_sum(raw[offsets['hdrLoc']:offsets['datLoc']+offsets['datSpan']])==0xffffffff
                                  and hdu.verify_datasum()==1)
        if not checks or not all(checks):
            raise ValueError('全分辨率FITS内置完整性校验失败')
        with fits.open(path,memmap=False) as hdus:
            field = next(h.data.astype(np.float32) for h in hdus if h.data is not None and h.data.ndim==2)
    if field.shape!=(4096,4096) or not np.isfinite(field).any():
        raise ValueError('FITS图像格式与记录不符')
    return field


def native_grid(keywords):
    if (keywords['BUNIT'].lower() not in ('gauss','mx/cm^2') or
            (keywords['CTYPE1'],keywords['CTYPE2'])!=('HPLN-TAN','HPLT-TAN') or
            (keywords['CUNIT1'],keywords['CUNIT2'])!=('arcsec','arcsec')):
        raise ValueError('原生磁图的物理单位或几何轴未核验')
    x,y,sx,sy,radius,roll = (float(keywords[k]) for k in ('CRPIX1','CRPIX2','CDELT1','CDELT2','RSUN_OBS','CROTA2'))
    if (not np.isfinite([x,y,sx,sy,radius,roll]).all() or not 1950<x<2150 or not 1950<y<2150
            or not .48<sx<.53 or not .48<sy<.53 or not 900<radius<1010
            or abs((roll+90)%180-90)>.5
            or any(abs(float(keywords[k]))>.01 for k in ('CRVAL1','CRVAL2'))):
        raise ValueError('原生磁图几何元数据超出验证范围')
    return x-1,y-1,radius/sx,radius/sy,np.deg2rad(roll)


def author_example(field, header, background):
    # Adapt the example's centering, clipping and crop to the deployed 1024 grid.
    # Preserve its explicit horizontal flip and separate it from WCS orientation.
    r = int(float(header['RSUN_OBS'])/float(header['CDELT1'])*1.1)
    if not 1800<=r<=2400:
        raise ValueError('原示例裁切超出图像')
    move = np.float32([[1,0,2048-float(header['CRPIX1'])],[0,1,float(header['CRPIX2'])-2048]])
    clipped = np.clip(np.flip(field,axis=1),-500,500)
    moved = cv2.warpAffine(clipped,move,(4096,4096),borderMode=cv2.BORDER_CONSTANT,borderValue=np.nan)
    if r<=2048:
        cropped = moved[2048-r:2048+r,2048-r:2048+r]
    else:
        margin = r-2048
        cropped = np.pad(moved,margin,mode='constant',constant_values=np.nan)
    target = zoom(cropped,1024/(2*r),order=1)
    return finite_render(target,(-500,500),(0,255),background)


def run(dataset, archive, package, parent, limb, output, native_cache=None):
    torch.set_num_threads(2)
    cv2.setNumThreads(1)
    output = output_path(output,dataset)
    cache = output if native_cache is None else output_path(native_cache,dataset)
    profile = read(parent/'profile.json')
    report = read(parent/'summary.json')
    previous = read(limb/'protocol.json')
    if report['test_accessed'] or previous['test_accessed'] or report['profile_sha256']!=digest(parent/'profile.json'):
        raise ValueError('既有开发配对未通过完整性校验')
    pools,sources = bridge.allocate(archive)
    used = set(read(parent/'protocol.json')['development_rows'])|set(previous['development_uris'])
    choices = bridge.even_selection([v for k,v in pools['validation'].items() if k not in used],16)
    registered = SegmentationDataset(dataset,'AR','validation')
    known = {row['uri']:row for row in registered.rows}
    protocol = {'code_sha256':digest(__file__),'input_sha256':sources,'profile_sha256':report['profile_sha256'],
                'prior_development_protocol_sha256':digest(limb/'protocol.json'),
                'manifest_sha256':digest(dataset/'manifest-hashes.json'),'weights_sha256':digest(package/'weights.safetensors'),
                'old_development_uris':[r['uri'] for r in choices],'modes':list(MODES),
                'native_archive_cache':str(cache),'test_accessed':False}
    file = output/'protocol.json'
    if file.exists() and read(file)!=protocol:
        raise ValueError('原生磁图研究协议已变更')
    atomic_json(file,protocol)
    model,card = load_model(package,device='cpu')
    if card['id']!='AR-A0-s42':
        raise ValueError('开发转换核对需要当前AR固定权重')

    def get(pair):
        try:
            return get_record(pair,cache)
        except (OSError,ValueError,KeyError) as exc:
            return {'error':str(exc)},None

    hits = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for number,(pair,(receipt,path)) in enumerate(zip(choices,pool.map(get,choices),strict=True),1):
            row = known[pair['uri']]
            if path is None:
                hits.append({'uri':row['uri'],'date':row['date'],'state':'unavailable','reason':receipt['error']})
                continue
            h = receipt['keywords']
            if tai_utc(h['T_REC']).isoformat()!=row['time_utc']:
                raise ValueError('4096和已登记JPG记录时刻不一致')
            native = read_native(path)
            low_raw = pair['folder']/pair['source']['filename']
            if digest(low_raw)!=pair['source']['sha256']:
                raise ValueError('小时1024缓存与已记录来源不同')
            low,low_meta = fits_field(low_raw)
            projection = sample(np.clip(native,-500,500),native_grid(h),profile['orientation'],
                                profile['geometry_adjustment'],bridge.X,bridge.Y)
            inputs = {'jpg':bridge.original_gray(registered,row),
                      'hourly1k':render_actions(low,source_grid(low_meta),profile)['paper_range_finite'],
                      'native_wcs':finite_render(projection,(-500,500),(0,255),profile['background']),
                      'author_example':author_example(native,h,profile['background'])}
            reference = np.load(registered.source(row['mask_uri']),allow_pickle=False)
            edge_ids = {int(i) for i in np.unique(reference) if i>0 and
                        np.median(bridge.DISTANCE[reference==i])>.75*bridge.DISPLAY_RADIUS}
            groups = {}
            for mode,pixels in inputs.items():
                score = pair_regions(bridge.predicted(model,pixels,card['config']['size']),reference,'AR')
                ids = {r['reference'] for r in score['matching_regions']}
                groups[mode] = {'score':score,'outer_disk_matched':len(ids&edge_ids)}
            hits.append({'uri':row['uri'],'date':row['date'],'state':'completed','edge_references':len(edge_ids),
                         'native_fits_sha256':receipt['sha256'],'results':groups})
            atomic_json(output/'progress.json',{'state':'evaluating','visited':number,'total':len(choices),'updated_utc':now()})
    atomic_json(output/'rows.json',hits)
    records = [r for r in hits if r['state']=='completed']
    scores = {mode:{**totals([r['results'][mode]['score'] for r in records]),
                    'outer_disk_matched':sum(r['results'][mode]['outer_disk_matched'] for r in records)} for mode in MODES}
    result = {'state':'completed','planned_images':len(choices),'verified_images':len(records),
              'outer_disk_reference_count':sum(r['edge_references'] for r in records),'results':scores,
              'scope':'Paired, already available development data; author_example is adapted to a 1024 display.',
              'release_approved':False,'test_accessed':False,'protocol_sha256':digest(file),
              'rows_sha256':digest(output/'rows.json'),'updated_utc':now()}
    atomic_json(output/'summary.json',result)
    return result


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','archive','package','parent','limb','output'):
        parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--native-cache',type=Path)
    print(run(**vars(parser.parse_args())),flush=True)
