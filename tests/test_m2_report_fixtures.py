"""Synthetic frozen outputs only: no crawler/parser runs to construct report fixtures."""
import csv
import hashlib
import json
from pathlib import Path
import pyarrow as pa
import pyarrow.parquet as pq
from m2_report.common import COUNTERS, SCHEMAS, sha, write_json
from m2_report.preflight import RangeSpec


def remake(root, *, manifest_update=None):
    root=Path(root);m=json.loads((root/'manifest.json').read_text())
    for key in ('elements','hierarchy','bibtex','coverage.csv'):
        name=key if key=='coverage.csv' else key+'.parquet'
        p=root/name
        rows=sum(1 for _ in csv.DictReader(p.open())) if key=='coverage.csv' else pq.ParquetFile(p).metadata.num_rows
        m['outputs'][key]={'rows':rows,'sha256':sha(p),'bytes':p.stat().st_size}
    if manifest_update:manifest_update(m)
    write_json(root/'manifest.json',m)


def fixture_range(root, index, *, audit=False):
    root=Path(root);root.mkdir()
    pub=f'250{index+1}.00001';empty=f'250{index+1}.00002';prefix=pub.replace('.','-')
    elements=[{'element_id':prefix+'#root1','arxiv_id':pub,'kind':'document','content':'v1'},
              {'element_id':prefix+'#root2','arxiv_id':pub,'kind':'document','content':'v2'},
              {'element_id':prefix+'#s1','arxiv_id':pub,'kind':'sentence','content':'Synthetic private text, never public.'}]
    hierarchy=[{'arxiv_id':pub,'version':v,'element_id':prefix+'#s1','parent_id':prefix+f'#root{v}'} for v in (1,2)]
    bibtex=[{'arxiv_id':pub,'citation_key':'ref1','entry_type':'article','title':'private title',
             'authors':['private name'],'year':2020,'doi':None,'journal':'venue','url':None}]
    for key,rows in [('elements',elements),('hierarchy',hierarchy),('bibtex',bibtex)]:
        pq.write_table(pa.Table.from_pylist(rows,schema=SCHEMAS[key]),root/(key+'.parquet'))
    processed=[]
    for paper in (pub,empty):
        stats={k:0 for k in COUNTERS};stats['versions_total']=2 if paper==pub else 1
        if paper==pub:stats.update(versions_parsed=2,elements_before=4,elements_after=3,bibtex_before=3,bibtex_after=1,bibtex_duplicates=1,bibtex_unexportable=1,bibtex_unresolved=1,citations_unresolved=1)
        else:stats['versions_empty']=1
        processed.append({'arxiv_id':paper,**stats,'seconds':2.0 if paper==pub else 0.0})
    with (root/'coverage.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=['arxiv_id',*COUNTERS,'seconds']);w.writeheader();w.writerows(processed)
    totals={k:sum(r[k] for r in processed) for k in COUNTERS}
    manifest={'schema_version':1,'parser_version':'1.0.0','parser_policy':{'include_partial':False,'policy_fingerprint':'1'*64},
         'resume':{'requested':True,'effective':True,'disabled_reason':None},'limit':None,
         'papers_total':2,'papers_processed':2,'versions':{k:totals[k] for k in COUNTERS[:8]},
         'elements':{'before_dedup':4,'after_dedup':3,'deduplicated':1},
         'bibtex':{'before_dedup':3,'after_dedup':1,'deduplicated':1,'unexportable':1,'unresolved':1},
         'quality':{k:totals[k] for k in ('citations_unresolved','bibtex_conflicts','bibtex_conflict_fields','bibtex_unexportable','bibtex_unresolved')},
         'timing':{'elapsed_seconds':2.,'average_seconds_per_publication':1.},'memory':{'peak_rss_bytes':10_000_000},
         'storage':{'output_bytes':123456,'parts_bytes':200},'validation':{'ok':True,'errors':[],'warnings':[]},'errors':[],
         'fingerprints':{'input':hashlib.sha256(json.dumps(sorted([pub,empty])).encode()).hexdigest(),'config':'2'*64,
                 'schema':hashlib.sha256(''.join(str(s) for s in SCHEMAS.values()).encode()).hexdigest()},
         'outputs':{},'software':{'python':'3.14.7','pyarrow':pa.__version__}}
    write_json(root/'manifest.json',manifest);write_json(root/'checkpoint.json',{'private':'synthetic'});write_json(root/'errors.json',[])
    if audit:
        (root/'bibtex_audit.json').write_text('NOT JSON and must not be read by default')
    remake(root)
    return RangeSpec(f'range-{index}',root,frozenset([pub,empty]))


def four_ranges(tmp_path):
    return [fixture_range(tmp_path/f'range-{i}',i,audit=i in (0,2)) for i in range(4)]


def pins_for(specs,path):
    value={'schema_version':1,'e1_release':'synthetic-release','member_m2_sha256':{f'member-{i}':{
         f'M2/{n}':sha(s.parsed_root/n) for n in ('elements.parquet','hierarchy.parquet','bibtex.parquet','manifest.json')}
         for i,s in enumerate(specs)}}
    write_json(path,value)
    return path
