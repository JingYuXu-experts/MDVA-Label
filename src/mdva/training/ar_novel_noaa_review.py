"""Show where the matched AR cohort intervention changed references, by subgroup."""
import argparse
from collections import Counter,defaultdict
from pathlib import Path

from .ar_protected_merge import matched_ids
from .ar_training_coverage import group_names
from .durable import atomic_json
from .journal import read
from .runtime import digest,output_path


def run(dataset,training,coverage,output):
    result,protocol=read(training/'summary.json'),read(training/'protocol.json')
    catalog,inventory=read(coverage/'summary.json'),read(coverage/'protocol.json')
    if (any(r['test_accessed'] for r in (result,protocol,catalog,inventory))
            or result['protocol_sha256']!=digest(training/'protocol.json')
            or catalog['train_sha256']!=digest(coverage/'train.json')
            or inventory['manifest_sha256']!=digest(dataset/'manifest-hashes.json')
            or result['results']['hold']['rows_sha256']!=digest(training/'hold.json')):
        raise ValueError('留出样本和实际模型输出无法复现')
    by_uri={r['uri']:r for r in read(coverage/'train.json')}
    rows=read(training/'hold.json')
    groups=defaultdict(Counter)
    changed=[]
    for row in rows:
        item=by_uri[row['uri']]
        pred=[matched_ids(row[k]) for k in ('production','control','score')]
        for region in item['regions']:
            ref=region['id']
            labels=group_names(region)
            frozen,matched,targeted=(ref in pieces for pieces in pred)
            for name in labels:
                groups[name].update({'references':1,'frozen':int(frozen),'control':int(matched),
                                     'targeted':int(targeted),'recovered_vs_control':int(targeted and not matched),
                                     'lost_vs_control':int(matched and not targeted)})
            if len({frozen,matched,targeted})>1:
                changed.append({'uri':row['uri'],'date':item['date'],'reference':ref,'groups':labels,
                                'frozen':frozen,'control':matched,'targeted':targeted})
    if len(rows)!=96 or groups['all']['references']!=result['results']['hold']['versus_frozen']['baseline']['references']:
        raise ValueError('留出分组范围不完整')
    atomic_json(output/'changed-regions.json',changed)
    report={'state':'completed','groups':dict(groups),'changed_regions':len(changed),'images':96,
            'rows_sha256':digest(output/'changed-regions.json'),'source_sha256':digest(training/'summary.json'),
            'test_accessed':False,'deployed':False}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for key in ('dataset','training','coverage','output'):
        p.add_argument('--'+key,type=Path,required=True)
    args=p.parse_args()
    args.output=output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
