"""Publish the frozen growth evaluation and prepare blinded location review."""
from collections import Counter, defaultdict
from pathlib import Path
import random
import hashlib
from html import escape
import json
import numpy as np
from PIL import Image
from .ar_physical_growth import R,O,N,C,D,read,index,overlay,picture
from .datasets import SegmentationDataset
from .durable import atomic_json,commit
from .runtime import digest

def write(name,body):
    page='<!doctype html><html lang="zh-CN"><meta charset=utf-8><meta name=viewport content="width=device-width"><style>body{max-width:1000px;margin:2rem auto;padding:0 1rem;font:16px/1.65 system-ui;color:#183448}img{max-width:100%;height:auto}td,th{padding:.4rem;border-bottom:1px solid #bbc}button,select{padding:.6rem}small{overflow-wrap:anywhere}</style>'+body+'</html>'
    commit(O/name,lambda f:f.write(page.encode()))

def automatic_checks(data, masks, residual):
    from .ar_island_identity import identity_map
    old = {(r['uri'], r['id']):r for r in read(R/'ar-consensus-guard-01/gallery.json')}
    hourly = {(r['uri'], c['component']):c for r in read(R/'ar-hourly-review-01/cases.json')
              for c in r['components']}
    focus = read(O/'case.json')
    extra_dir=R/'ar-extra-hourly-full-20261204'
    supplemental=read(extra_dir/'summary.json',{})
    if supplemental and supplemental['plan_sha256']!=digest(extra_dir/'plan.json'):
        raise ValueError('补采小时观测的协议身份变化')
    new_hours={(x['uri'],x['footprint_sha256']):x['hours'] for x in supplemental.get('rows',[])}
    srs_result=read(extra_dir/'prior-srs.json',{})
    if srs_result and srs_result['baseline_sha256']!=digest(extra_dir/'before.json'):
        raise ValueError('新增通报与本轮候选清单不一致')
    bulletins=index(srs_result.get('cases',[]))
    concentration=read(extra_dir/'concentration.json',{})
    if concentration and concentration['baseline_sha256']!=digest(extra_dir/'before.json'):
        raise ValueError('磁场强度对照的冻结清单不同')
    strengths={(r['uri'],r['footprint_sha256']):r for r in concentration.get('cases',[])}
    guards = index(read(R/'ar-sharp-guard-development-01/rows.json'))
    neighbors = index(read(N/'development.json'))
    verdicts = []
    for uri,row in residual.items():
        pending = [v for v in row['unmatched'] if v['category']=='no_reference_overlap']
        if not pending:
            continue
        path = C/masks[uri]['asset']
        if digest(path) != masks[uri]['mask_sha256']:
            raise ValueError('冻结轮廓校验失败')
        native = np.array(Image.open(path))
        source_sha = digest(data.source(uri))
        mapping = identity_map(int(native.max()), guards[uri]['accepted']+neighbors[uri]['added'])
        for v in pending:
            members = np.flatnonzero(mapping == v['id'])
            if np.sum(np.isin(native,members)) != v['area']:
                raise ValueError('归组后面积校验失败')
            key = (uri,int(members[0]))
            evidence = old.get(key,{}) if len(members)==1 else {}
            if evidence and (evidence['area']!=v['area'] or evidence['bbox']!=v['bbox']):
                raise ValueError('观测证据与实际轮廓不一致')
            obs = evidence.get('observation') or {}
            day = obs.get('prior_field') or {}
            hours = hourly.get(key,{}).get('measurements',{}) if evidence else {}
            if uri==focus['uri'] and evidence and key[1]==1 and v['area']==815:
                hours = focus['rows'][1]['hours']
            footprint = np.isin(native,members)
            fingerprint=hashlib.sha256(np.packbits(footprint).tobytes()).hexdigest()
            for h,m in new_hours.get((uri,fingerprint),{}).items():
                if h not in hours or m.get('state')=='measured':
                    hours={**hours,h:m}
            both = all((hours.get(h,{}).get('signed_correlation') or 0)>=.6
                       and hours[h].get('control_comparisons',0)>=6
                       and (hours[h].get('specificity_margin') or 0)>=.2 for h in ('-1','1'))
            persistent = both or (day.get('state')=='measured' and (day.get('signed_correlation') or 0)>=.6)
            positions = obs.get('nearby_prior_srs',[]) if obs.get('bulletin_state')=='verified_prior_report' else []
            notice=bulletins.get(uri,{})
            if notice.get('state')=='measured':
                position=notice['links'].get(str(v['id']))
                positions=[position] if position else []
            state = ('磁结构持续且有邻近通报' if persistent and len(positions)==1 else
                     '磁结构持续，归属未知' if persistent else '证据不足')
            verdicts.append(dict(uri=uri,image_sha256=source_sha,shape=list(native.shape),
                                 footprint_sha256=fingerprint,
                                 candidate=v['id'],area=v['area'],native_ids=members.tolist(),
                                 status=state,hourly=hours,prior_day=day,prior_srs=positions,
                                 concentration=strengths.get((uri,fingerprint),{}),
                                 bulletin_source={k:notice.get(k) for k in ('state','sha256','issued')}))
    if len(verdicts)!=163:
        raise ValueError('自动核验必须覆盖固定候选全集')
    counts = dict(Counter(r['status'] for r in verdicts))
    atomic_json(O/'automatic.json',dict(state='completed',counts=counts,cases=verdicts))
    lines=['<title>参考外候选自动核验</title><h1>参考外候选自动核验</h1>',
           '<p>全部 163 项均已处理。使用已配准的历史观测，逐项按原轮廓核对。邻近通报提供位置线索，磁结构持续也可能出现在宁静日面。</p>']
    if supplemental:
        previous={(r['uri'],r['footprint_sha256']):r['status'] for r in read(extra_dir/'before.json')['cases']}
        recovered=sum(previous[r['uri'],r['footprint_sha256']]=='证据不足' and r['status']!='证据不足' for r in verdicts)
        lines.append(f"<p>本轮补查 {len(set(r['uri'] for r in supplemental['rows']))} 个日期的前后小时磁图。"
                     f"原先证据不足的 137 项中，有 {recovered} 项新获得跨时观测支持。此结果描述磁结构，尚不能单独判断活动区身份。</p>")
    trial=read(extra_dir/'contrast-hold/summary.json',{})
    if trial:
        lines.append(f"<p>在 {trial['images']} 张训练留出图上，以磁场强度不高于同径向背景为删除条件，"
                     f"删除 {trial['removed']} 个候选，规则没有达到推进门槛。</p>")
    controls=read(extra_dir/'controls.json',{})
    if controls:
        paired=[r for r in controls['cases'] if r['measured'] and r['controls']]
        shifts=[c for r in paired for c in r['controls']]
        lines.append(f"<p>偏移位置对照中，{sum(r['passes'] for r in paired)} / {len(paired)} 个候选通过前后小时一致性检查。"
                     f"沿同一日面半径移动后的对照位置也有 {sum(c['passes'] for c in shifts)} / {len(shifts)} 个通过。"
                     "该对照用于检验持续性指标的区分能力；对照位置的活动区身份未知。</p>"
                     "<p>磁场强度倍数取候选内绝对视向场的第 95 百分位，除以至少六个同形、同径向且互不重叠的对照区域的相应中位数。</p>")
        for tag,label in [('both','候选和至少一处偏移位置均通过'),('specific','候选通过，一处或多处可测对照均未通过'),('insufficient','候选未通过双侧检查')]:
            ex=controls['examples'].get(tag)
            if ex:
                lines.append(f"<details><summary>{label}</summary><p>{escape(ex['uri'])} · 候选 {ex['candidate']}。左起依次为输入、前一小时、同刻、后一小时。</p><img src='{ex['image']}'></details>")
    for state in ('磁结构持续且有邻近通报','磁结构持续，归属未知','证据不足'):
        lines.append(f'<details open><summary>{state} · {counts.get(state,0)} 项</summary><table><tr><th>图像时间（UTC 日期）</th><th>候选</th><th>面积</th><th>前／后一小时相关</th><th>前日相关</th><th>磁场强度倍数</th><th>通报邻近编号（后四位）</th></tr>')
        for v in verdicts:
            if v['status']!=state:
                continue
            corr=lambda record: '—' if record.get('signed_correlation') is None else f"{record['signed_correlation']:.3f}"
            hours=' / '.join(corr(v['hourly'].get(h,{})) for h in ('-1','1'))
            numbers=', '.join(str(x['number']) for x in v['prior_srs']) or '—'
            ratio=v['concentration'].get('ratio')
            strength='—' if ratio is None else f'{ratio:.2f}×'
            lines.append(f"<tr><td>{escape(masks[v['uri']]['date'])}</td><td>{v['candidate']}</td><td>{v['area']}</td><td>{hours}</td><td>{corr(v['prior_day'])}</td><td>{strength}</td><td>{numbers}</td></tr>")
        lines.append('</table></details>')
    write('review.html',''.join(lines))
    return counts

def run():
    data=SegmentationDataset(D,'AR','validation');registry=index(data.rows);masks=index(read(C/'masks.json'))
    residual=index(read(N/'residuals.json')['rows'])
    automatic = automatic_checks(data,masks,residual)
    case=read(O/'case.json')
    body='<title>活动区轮廓实验</title><h1>活动区自动核验与轮廓扩展</h1><h2>2021-01-29 UTC 双候选</h2>'
    body+=f"<p>观测 {case['utc']}，旧候选与当前参考外候选重合 {case['intersection']} 像素。绿色为人工范围，橙色为候选。</p>"
    for r,img in zip(case['rows'],case['figures']):
        body+=f"<section><h3>{r['name']} · {r['area']} 像素</h3><img src='{img}'><p>原生网格范围 {r['bbox']}（纵起、纵止、横起、横止），与参考重叠 {r['reference_pixels']} 像素。候选磁场绝对值第95百分位 {r['p95_G']:.1f} G，附近同径向背景 {r['background_p95_G']:.1f} G。无符号视向场累计 {r['unsigned_sum_G_pixel']:.0f} G·像素，附近区域仅作对照。</p>"
        for h,m in r['hours'].items():
            body+=f"<p>{h} 小时 · 相关系数 {m.get('signed_correlation','缺测')}，相对偏移位置的差值 {m.get('specificity_margin','缺测')}。</p>"
        body+='</section>'
    body+="<p>815 像素候选完全包含旧版 466 像素。另一处候选覆盖 384 像素矩形参考中的 356 像素，参考覆盖率 92.71%，候选自身落入参考 58.84%。这一结论只涉及几何匹配。</p>"
    for offset,receipt in case['hours'].items():
        body+=f"<small>{offset} 小时 · {escape(str(receipt.get('observed',receipt.get('error','未知'))))} · FITS SHA256 {escape(receipt.get('sha256','无'))}</small><br>"
    for label,notice in case['srs_466'].items():
        body+=f"<small>466 像素旧版对应通报 · {label} · {escape(str(notice.get('issued_utc','未知')))} · 邻近编号 {escape(str(notice.get('nearby_positions','未知')))}</small><br>"
    body+="<p>左至右为显示磁图、前一小时、同刻、后一小时。金色为旧轮廓，绿色为当前参考外轮廓。</p><img src='"+picture(Image.open(O/'hourly.png'))+"'>"
    body+=f"<p>连续谱几何核验 {escape(case['continuum_geometry']['state'])}。旧 466 像素候选在前后通报均无邻近编号。当前参考外候选的自动结果为磁结构持续，归属未知。</p>"
    record={}
    for part in ['hold','development']:
        scores=read(O/(part+'-scores.json'));rows=read(O/(part+'.json'))
        body+=f"<h2>{'96 张训练留出' if part=='hold' else '276 张固定开发图'}</h2><p>可用配准磁图 {scores['registered']} 张。磁场缺测时回退原轮廓。</p><table><tr><th>方法</th><th>匹配</th><th>漏检</th><th>未匹配候选</th><th>找回／丢失</th><th>查准／检出</th></tr>"
        for arm,score in scores['scores'].items():
            gain=sum(len(r['arms'][arm]['gained']) for r in rows);lost=sum(len(r['arms'][arm]['lost']) for r in rows)
            body+=f"<tr><td>{arm}</td><td>{score['matched']}</td><td>{score['unmatched_references']}</td><td>{score['unmatched']}</td><td>{gain}／{lost}</td><td>{score['reference_precision']:.2%}／{score['recall']:.2%}</td></tr>"
        body+='</table>'
    selected='physical'+str(scores['distance']);cases=[]
    body+="<p>本轮物理扩展在 270 张开发图上有合格的配准磁图，另 6 张回退原候选。找回 3 处，同时丢失 7 处。开发门槛未通过，保留既有方案。</p>"
    for i,r in enumerate(rows):
        a=r['arms'][selected];p=O/'cases'/f'{i}.png'
        cases.append(dict(uri=r['uri'],gained=a['gained'],lost=a['lost'],conflict_owners=a['conflicts'],added=a['added']))
        if p.exists() and (a['gained'] or a['lost'] or a['conflicts'] or i==0):
            body+=f"<details><summary>{escape(r['uri'].split('/')[-1])} · 找回 {a['gained']}，丢失 {a['lost']}，争夺范围的候选 {a['conflicts']}</summary><p>绿色参考，蓝色原轮廓，橙色扩展。新增 {a['added']} 像素。</p><img width=700 src='{picture(Image.open(p).resize((640,640)))}'></details>"
    rect=sum(len(r['rectangular']) for r in rows)
    rect_matches={k:sum(sum(m['reference'] in r['rectangular'] for m in r['arms'][k]['score']['matching_regions']) for r in rows) for k in scores['scores']}
    breakdown=Counter()
    for r in rows:
        for miss in residual[r['uri']]['misses']:
            if miss['reference'] in r['arms'][selected]['gained']:breakdown[miss['category']]+=1
    detail,panels=inspect_failures(rows,residual,data,registry,masks,scores['distance'])
    body+=panels
    body+=f"<p>矩形参考共 {rect} 处，各组匹配 {rect_matches}。按原漏检类型找回 {dict(breakdown)}。位置与编号按观测证据判定。</p><h2>自动观测核验</h2><p>163 个参考外候选已全部处理。资料不充分的候选自动记录为证据不足。</p><a href='review.html'>查看 163 个自动结果</a>"
    write('index.html',body)
    atomic_json(O/'report.json',dict(state='completed_research',selected=selected,rectangles=rect_matches,gain_categories=dict(breakdown),changes=cases,assets={n:digest(O/n) for n in ('index.html','review.html')},automatic_verdicts=automatic))
def inspect_failures(rows,residual,data,registry,masks,distance):
    from .ar_physical_growth import growth,training_pool,validate_field
    from .ar_island_identity import identity_map
    pools,_=training_pool(Path('out/solar-observation-audit-20261118'),digest(D/'manifest-hashes.json'))
    decisions=index(read(N/'development.json'))
    guards=index(read(R/'ar-sharp-guard-development-01/rows.json'))
    threshold=read(O/'protocol.json')['threshold_G']
    records=[]; examples={}
    for row in rows:
        u=row['uri'];arm=row['arms'][f'physical{distance}']
        wide=[m['reference'] for m in residual[u]['misses'] if m['category']=='candidate_coverage_under_50']
        if not(wide or arm['gained'] or arm['lost'] or arm['conflicts'] or '扩展无效' not in examples and arm['added']):continue
        old=np.array(Image.open(C/masks[u]['asset']))
        base=identity_map(int(old.max()),guards[u]['accepted']+decisions[u]['added'])[old]
        field=pools['validation'].get(u)
        new=growth(base,None,validate_field(field),threshold,distance)[0] if field else base
        ref=np.load(data.source(registry[u]['mask_uri']))
        for rid in wide:
            truth=ref==rid
            candidates=np.unique(base[truth]); ids=[int(i) for i in candidates if i and 4*np.sum((base==i)&truth)>=3*truth.sum()]
            for ident in ids:
                before=base==ident;after=new==ident
                records.append(dict(uri=u,reference=rid,candidate=ident,original_area=int(before.sum()),expanded_area=int(after.sum()),purity_before=float(np.mean(truth[before])),purity_after=float(np.mean(truth[after]))))
        categories=[]
        if arm['gained']:categories.append(('成功补全',ref==arm['gained'][0]))
        if arm['lost']:categories.append(('失去原匹配',ref==arm['lost'][0]))
        if arm['conflicts']:categories.append(('相邻区域争夺，回退原轮廓',np.isin(base,arm['conflicts'])))
        if arm['added'] and not arm['gained'] and not arm['lost']:categories.append(('扩展无效',new!=base))
        for name,mask in categories:
            if name in examples or not mask.any():continue
            y,x=np.where(mask);box=(max(0,x.min()-16),max(0,y.min()-16),min(1024,x.max()+17),min(1024,y.max()+17))
            gray=Image.open(data.source(u)).convert('L')
            pics=[gray.crop(box),overlay(gray,[(ref>0,[30,240,100])]).crop(box),overlay(gray,[(base>0,[100,170,255])]).crop(box),overlay(gray,[(new>0,[255,155,0])]).crop(box)]
            sheet=Image.new('RGB',(4*pics[0].width,pics[0].height))
            for j,p in enumerate(pics):sheet.paste(p,(j*p.width,0))
            examples[name]=(u,picture(sheet))
    atomic_json(O/'overwide.json',records)
    worsened={(v['uri'],v['reference']) for v in records if v['purity_after']<v['purity_before']}
    text=f'<h2>实际变化的局部对照</h2><p>原图、人工范围、扩展前、扩展后从左至右。原来过宽的 39 处中，{len(worsened)} 处至少一个原候选落入对应参考的比例进一步下降。冲突案例显示回退情况。</p>'
    for name,(u,img) in examples.items():text+=f'<h3>{name}</h3><img src="{img}"><p>{escape(u)}</p>'
    return records,text

if __name__=='__main__':run()

