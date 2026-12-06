"""Check whether an earlier matched NOAA region exists for persistent AR misses."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime,timedelta
from pathlib import Path

from .datasets import SegmentationDataset
from .durable import atomic_json
from .forecast_region_join import load_region_mapping
from .journal import read
from .runtime import digest, output_path


def prior_evidence(history, stamp, number, frequencies):
    if number is None or frequencies[number]!=1:
        return 'current_identity_unavailable'
    seen = [r for r in history.get(number,[]) if timedelta(hours=18)<=stamp-r[0]<=timedelta(hours=30)]
    if len(seen)!=1 or seen[0][2]:
        return 'ambiguous_prior' if seen else 'no_prior_reference_in_window'
    return 'prior_matched' if seen[0][1] else 'prior_unmatched'


def run(dataset,stability,coverage,output):
    source = read(stability/'summary.json')
    manifest = read(coverage/'protocol.json')
    if (source['state']!='completed' or source['test_accessed'] or manifest['test_accessed']
            or digest(stability/'per-reference.json')!=source['per_reference_sha256']
            or manifest['manifest_sha256']!=digest(dataset/'manifest-hashes.json')):
        raise ValueError('固定开发区域和既有映射核验不一致')
    dev = SegmentationDataset(dataset,'AR','validation')
    path = dev.source('@ssafd/AR/MASK-NOAA.xlsx')
    if digest(path)!=manifest['mapping_sha256']:
        raise ValueError('NOAA 与参考实例对应表内容变化')
    mapping = load_region_mapping(path)
    cases = defaultdict(list)
    for row in read(stability/'per-reference.json'):
        cases[row['uri']].append(row)
    history = defaultdict(list)
    tally = defaultdict(Counter)
    audit = []
    for item in sorted(dev.rows,key=lambda r:datetime.fromisoformat(r['time_utc'])):
        uri,stamp = item['uri'],datetime.fromisoformat(item['time_utc'])
        pool = {r['reference']:mapping.get((Path(uri).stem,r['reference']),set()) for r in cases[uri]}
        freq = Counter(value for numbers in pool.values() for value in numbers)
        current = []
        for row in cases[uri]:
            numbers = pool[row['reference']]
            number = next(iter(numbers)) if len(numbers)==1 else None
            evidence = prior_evidence(history,stamp,number,freq)
            scope = 'found_in_at_least_one_seed' if row['matched_seeds'] else 'missed_in_all_seeds'
            tally[scope][evidence]+=1
            if scope=='missed_in_all_seeds' and row['original_seed17_condition']=='no_predicted_pixels':
                tally['persistently_zero_overlap'][evidence]+=1
            audit.append({'uri':uri,'reference':row['reference'],'noaa':number,'status':evidence,'scope':scope})
            # Preserve ambiguous mappings as disqualifying prior rows.
            for value in numbers:
                current.append((value,(stamp,'17' in row['matched_seeds'],len(numbers)>1)))
        for number,record in current:
            history[number].append(record)
    atomic_json(output/'cases.json',audit)
    report = {'state':'completed','groups':dict(tally),'validation_images':len(dev.rows),'hours_before':[18,30],
              'scope':'Oracle identity audit only. Earlier match uses seed 17 and a human identity. No prediction or relocation.',
              'mapping_sha256':digest(path),'source_sha256':digest(stability/'summary.json'),
              'rows_sha256':digest(output/'cases.json'),'test_accessed':False}
    atomic_json(output/'summary.json',report)
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('dataset','stability','coverage','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    args = parser.parse_args()
    args.output = output_path(args.output,args.dataset)
    print(run(**vars(args)),flush=True)
