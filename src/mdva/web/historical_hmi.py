"""Registered JSOC hourly LOS source for local research audits, not public URL proxy."""
from datetime import datetime
import re
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


def source_url(nominal_tai):
    try:stamp=datetime.strptime(nominal_tai,'%Y%m%d_%H%M%S')
    except (ValueError,TypeError):raise ValueError('HMI名义TAI时刻格式无效') from None
    if not 2010<=stamp.year<=2026 or stamp.minute or stamp.second:
        raise ValueError('仅允许登记历史整点HMI资料')
    filename=f'hmi.M_720s.{nominal_tai}_TAI.fits'
    return f'https://jsoc1.stanford.edu/data/hmi/fits/{stamp:%Y/%m/%d}/{filename}',filename


class HmiRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        target=urlparse(newurl)
        if (target.scheme!='https' or target.hostname!='jsoc1.stanford.edu'
                or target.port not in (None,443) or target.username or target.password
                or not target.path.startswith('/data/hmi/fits/')):
            raise ValueError('HMI资料发生未登记跳转')
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def inspect_hourly_header(nominal):
    url,filename = source_url(nominal)
    try:
        with build_opener(HmiRedirect()).open(Request(url,method='HEAD',headers={'User-Agent':'MDVA local research'}),timeout=12) as response:
            mime = response.headers.get_content_type()
            return {'state':'fits_http_available' if mime in ('application/fits','image/fits') and response.status==200 else 'unverified_response',
                    'url':url,'filename':filename,'http_status':response.status,'content_type':mime,
                    'content_length':response.headers.get('Content-Length')}
    except (OSError,ValueError) as exc:
        code = getattr(exc,'code',None)
        if code is not None:
            return {'state':'not_found' if code==404 else 'unavailable','url':url,'http_status':code}
        return {'state':'unavailable','url':url,'error':str(exc)}


class _ExactRecordURL(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        raise ValueError('JSOC登记的观测记录发生跳转')


def fetch_native_record(query):
    if not query or any(char in query for char in '#\r\n'):
        raise ValueError('无效的JSOC记录查询')
    url = 'http://jsoc.stanford.edu/cgi-bin/ajax/jsoc_info?'+query
    with build_opener(_ExactRecordURL()).open(Request(url),timeout=15) as response:
        raw = response.read(65537)
    if len(raw)>65536:
        raise ValueError('JSOC元数据长度异常')
    return raw


def fetch_native_magnetogram(url):
    if not re.fullmatch(r'https://jsoc1\.stanford\.edu/SUM[0-9]+/D[0-9]+/S[0-9]+/magnetogram\.fits',url):
        raise ValueError('未登记的原生磁图地址')
    with build_opener(_ExactRecordURL()).open(Request(url),timeout=30) as response:
        if response.headers.get_content_type() not in ('application/fits','image/fits'):
            raise ValueError('响应不是HMI FITS')
        length = response.headers.get('Content-Length')
        raw = response.read(32*1024*1024+1)
    if len(raw)>32*1024*1024 or not raw.startswith(b'SIMPLE  ') or (length and len(raw)!=int(length)):
        raise ValueError('全分辨率来源有不完整的FITS响应')
    return raw


def download_hmi_hourly(nominal_tai):
    url,filename=source_url(nominal_tai)
    with build_opener(HmiRedirect()).open(Request(url,headers={'User-Agent':'MDVA-local-research/1.0'}),timeout=25) as response:
        target=urlparse(response.geturl())
        if target.scheme!='https' or target.hostname!='jsoc1.stanford.edu' or target.port not in (None,443):
            raise ValueError('HMI资料来源身份不符')
        length=response.headers.get('Content-Length');raw=response.read(16*1024*1024+1)
    if len(raw)>16*1024*1024 or length is not None and len(raw)!=int(length):
        raise ValueError('HMI资料下载长度异常')
    if not raw.startswith(b'SIMPLE  '):raise ValueError('响应不是HMI FITS')
    return raw,{'url':url,'filename':filename,'nominal_tai':nominal_tai,
        'kind':'historical hourly HMI source; processing/cadence/resolution and operational availability require header review'}
