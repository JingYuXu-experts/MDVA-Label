"""Render the paired location experiment with date-block uncertainty and inspectable examples."""
from datetime import date, timedelta
from html import escape
import re

import numpy as np

from .ar_point_detection import OUT, score
from .durable import atomic_json, commit
from .journal import read


def report():
    rows = read(OUT/'development.json')
    blocks = {}
    for row in rows:
        stamp = re.search(r'\.(\d{8})_(\d{6})_TAI',row['uri'])
        # All archived AR samples here were taken at 00:00 TAI (previous UTC day).
        if not stamp or stamp[2]!='000000':
            raise ValueError('观测时间需重新换算')
        utc = date.fromisoformat(stamp[1])-timedelta(days=1)
        block = (utc-date(1970,1,1)).days//27
        totals = blocks.setdefault(block,np.zeros((2,3),dtype=int))
        for i,key in enumerate(('grouped','ranked')):
            totals[i] += [row[key][v] for v in ('matched','unmatched','missed')]
    values = np.array(list(blocks.values()))
    rand = np.random.default_rng(2026)
    draws = values[rand.integers(len(values),size=(2000,len(values)))].sum(axis=1)
    tp, fp, fn = draws.transpose(2,0,1)
    scores = [tp/(tp+fp),tp/(tp+fn),2*tp/(2*tp+fp+fn)]
    ci = {name:np.percentile(100*(s[:,1]-s[:,0]),[2.5,97.5]).tolist()
          for name,s in zip(('precision','recall','f1'),scores)}
    atomic_json(OUT/'paired-blocks.json',dict(blocks=len(blocks),replicates=2000,seed=2026,interval_pp=ci))
    names = {'single':'单个模型','grouped':'现有归组','ranked':'新定位模型'}
    table = ''
    for key,name in names.items():
        s=score([r[key] for r in rows])
        table+=f"<tr><td>{name}</td>"+''.join(f"<td>{s[k]}</td>" for k in ('matched','missed','unmatched'))+''.join(f"<td>{100*s[k]:.2f}%</td>" for k in ('precision','recall','f1'))+"</tr>"
    images=''
    for key,title in [('gained','新方法找回'),('lost','新方法丢失')]:
        ex=read(OUT/(key+'.json'))
        images+=f"<figure><h3>{title}</h3><a href='{key}.png'><img src='{key}.png'></a><figcaption>{escape(ex['uri'].split('/')[-1])}<br>参考区域编号 {escape(str(ex['ids']))}</figcaption></figure>"
    page=f"""<!doctype html><meta charset=utf-8><title>活动区自动定位实验</title>
<style>body{{font:16px/1.65 system-ui;max-width:1100px;margin:32px auto;padding:0 20px;color:#192a36}}table{{border-collapse:collapse}}td,th{{padding:8px 12px;border-bottom:1px solid #ccc}}section{{display:flex;flex-wrap:wrap;gap:18px}}figure{{margin:0;flex:1;min-width:280px}}img{{width:100%}}figcaption{{overflow-wrap:anywhere}}</style>
<h1>活动区自动定位实验</h1><p>276 张开发磁图，762 处公开参考区域。每个预测轮廓取最靠近质心的内部像素，落在某处参考内计一次命中。同一区域重复报点计入未匹配。参考轮廓的形状会影响本指标。</p>
<table><tr><th>方法<th>找到<th>漏检<th>未匹配报点<th>查准率<th>检出率<th>F1</tr>{table}</table>
<p>三个种子的已有模型生成候选。新定位模型从面积、形状、强度和模型间一致性学习挑选候选。288 张训练图拟合、96 张训练留出图选择阈值 0.55。开发图曾用于历史研究。统计仅评价已有公开参考。</p>
<p>新方法相对现有归组的配对差值，按 {len(blocks)} 个 27 日历日块重采样 2,000 次。95% 区间（百分点）为查准率 [{ci['precision'][0]:.2f}, {ci['precision'][1]:.2f}]，检出率 [{ci['recall'][0]:.2f}, {ci['recall'][1]:.2f}]，F1 [{ci['f1'][0]:.2f}, {ci['f1'][1]:.2f}]。</p>
<h2>同一张图上两个方法的报点</h2><p>青色大圈为现有归组，橙色小圈为新方法，绿色为本例新增或丢失的参考边界。每组展示按清单顺序遇到的首例，点击可放大。</p><section>{images}</section>
<p><a href='development.json'>全部逐图坐标及匹配编号</a> · <a href='selection.json'>训练留出对照</a> · <a href='paired-blocks.json'>配对区间</a></p>"""
    commit(OUT/'report.html', lambda f:f.write(page.encode('utf-8')))


if __name__=='__main__':
    report()
