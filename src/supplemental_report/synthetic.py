"""Small synthetic receipts only; no pipeline execution."""
import csv
import hashlib
import json
from pathlib import Path
from m2_report.common import COUNTERS
from supplemental_report.common import sha, write_json
from supplemental_report.preflight import Spec
from supplemental_report.m2_coverage import aggregate

PAPER_FIELDS=('arxiv_id','discovery_status','metadata_exported','references_status','reference_count','discovery_attempts','references_attempts','reference_count_scope','references_status_scope','reference_versions_total','reference_versions_succeeded')


def csv_file(path,fields,rows):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(rows)


def make_fixture(tmp_path,run_counts=(1,1,1,1)):
    specs=[];pins={'schema_version':1,'report_commit':'8'*40,'m1_producer':'7'*40,'m2_producer':{'commit':'1'*40,'dirty':False},'handoffs':{},'ranges':{}}
    handoffs={m:tmp_path/m for m in ('m1','m2')};docs={m:{} for m in handoffs};all_rows={};group_perf={'sessions':sum(run_counts),'wall_time_coverage_complete':False,'mean_active_seconds_per_assigned_paper':None}
    for i in range(4):
        key=f'range-{i}';root=tmp_path/key;root.mkdir();recovery=tmp_path/'recovery' if i==0 else None
        if recovery:recovery.mkdir()
        export=(recovery or root)/'exports'/f'export-{i}';export.mkdir(parents=True)
        ids=frozenset({f'250{i+1}.00001',f'250{i+1}.00002'})
        rows={}
        for j,paper in enumerate(sorted(ids)):
            row={k:0 for k in COUNTERS};row.update(versions_total=2 if j==0 else 1,versions_parsed=1 if j==0 else 0,versions_empty=1,seconds=2.5 if j==0 else 0.5)
            rows[paper]=row;all_rows[paper]=row
            (root/'data'/paper/'versions'/'v1'/'source'/'tex').mkdir(parents=True)
            (root/'data'/paper/'versions'/'v1'/'source'/'tex'/'paper.tex').write_text('DO NOT OPEN')
        parsed=root/'parsed';parsed.mkdir()
        csv_file(parsed/'coverage.csv',['arxiv_id',*COUNTERS,'seconds'],[{'arxiv_id':p,**r} for p,r in rows.items()])
        for n in ('elements.parquet','hierarchy.parquet','bibtex.parquet','manifest.json','errors.json','checkpoint.json'):(parsed/n).write_text('not read')
        runs=[]
        for j in range(run_counts[i]):
            run_id=f'run-{i}-{j}';run={'run_id':run_id,'started_at':'2026-12-01T00:00:00+00:00','finished_at':'2026-12-01T00:00:10+00:00','incomplete':j==0,'wall_seconds':10.,'active_wall_seconds':9999}
            directory=root/'metrics'/run_id;directory.mkdir(parents=True)
            write_json(directory/'summary.json',run)
            write_json(directory/'environment.json',{'run_id':run_id,'config':{'secret':'never emitted'}})
            csv_file(directory/'resources.csv',['elapsed_seconds','utc','rss_bytes','disk_bytes'],[
                {'elapsed_seconds':0,'utc':'2026-12-01T00:00:00+00:00','rss_bytes':100,'disk_bytes':0},
                {'elapsed_seconds':2,'utc':'2026-12-01T00:00:02+00:00','rss_bytes':200,'disk_bytes':0},
                {'elapsed_seconds':10,'utc':'2026-12-01T00:00:10+00:00','rss_bytes':400,'disk_bytes':0}])
            csv_file(directory/'paper_metrics.csv',['arxiv_id','run_id','elapsed_seconds','complete'],[{'arxiv_id':p,'run_id':run_id,'elapsed_seconds':2,'complete':True} for p in ids])
            log=root/'logs'/run_id/'events.jsonl';log.parent.mkdir(parents=True)
            log.write_text(''.join(json.dumps({'run_id':run_id,'event':e,'elapsed_seconds':t,'job':[sorted(ids)[0],0,'discovery',0]})+'\n' for e,t in [('started',0),('finished',2)]))
            runs.append(run)
        write_json(export/'run_metrics.json',runs)
        csv_file(export/'paper_metrics.csv',PAPER_FIELDS,[dict(zip(PAPER_FIELDS,[p,'succeeded','True','succeeded','0','1','1','paper_union_including_legacy','legacy_paper','1','1'])) for p in ids])
        manifest={'schema_version':3,'run_id':export.name,'assigned_ids':2,'input_fingerprint':hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest(),'schema_fingerprint':'s'*64,
                  'contributing_run_ids':[r['run_id'] for r in runs],'missing_expected_jobs':0,'checksums':{n:sha(export/n) for n in ('run_metrics.json','paper_metrics.csv')}}
        write_json(export/'manifest.json',manifest)
        pin={'export_id':export.name,'export_manifest_sha256':sha(export/'manifest.json'),'schema_fingerprint':'s'*64,'run_ids':manifest['contributing_run_ids'],
             'm2_inputs':{'coverage.csv':sha(parsed/'coverage.csv'),'manifest.json':'b'*64},'include_partial':True}
        pins['ranges'][key]=pin
        performance={'sessions':len(runs),'active_wall_seconds':len(runs)*10.,'resource_sample_count':len(runs)*3,'rss_sampled_seconds':len(runs)*10.,'rss_time_weighted_mean_bytes':180.,'rss_peak_bytes':400.,
                     'paper_observed_span_sample_count':2,'paper_observed_span_mean_seconds':2.*len(runs),'discovery_observed_span_seconds':2.*len(runs)}
        docs['m1'][f'per_range/{key}/summary.json']={'coverage':{'assigned_papers':2},'performance':performance,'provenance':{'export_run_id':export.name,'export_manifest_sha256':pin['export_manifest_sha256'],'run_ids':pin['run_ids']}}
        docs['m1'][f'per_range/{key}/distributions.json']={}
        result=aggregate(rows)
        docs['m2'][f'per_range/{key}/summary.json']={'coverage':{'assigned_papers':2,'processed_papers':2,'counters':result['counters']}}
        docs['m2'][f'per_range/{key}/distributions.json']={'paper_seconds':result['paper_seconds']}
        specs.append(Spec(key,root,export,ids,recovery))
    for m in ('m1','m2'):
        docs[m]['summary.json']={'coverage':{'assigned_papers':8}}
        docs[m]['distributions.json']={}
    total=aggregate(all_rows)
    docs['m2']['summary.json']['coverage'].update(processed_papers=8,counters=total['counters'])
    docs['m2']['distributions.json']['paper_seconds']=total['paper_seconds']
    docs['m1']['summary.json']['performance']=group_perf
    docs['m1']['provenance.json']={'source_commit':pins['m1_producer'],'dirty':False}
    docs['m2']['provenance.json']={'schema_version':1,'code':pins['m2_producer'],'ranges':{k:{'input_sha256':p['m2_inputs'],'core':'verified','include_partial':True} for k,p in pins['ranges'].items()}}
    for m,root in handoffs.items():
        root.mkdir()
        for name,obj in docs[m].items():
            path=root/name;path.parent.mkdir(parents=True,exist_ok=True);write_json(path,obj)
        (root/'metric_dictionary.md').write_text('Frozen dictionary')
        pins['handoffs'][m]={p.relative_to(root).as_posix():sha(p) for p in root.rglob('*') if p.is_file()}
    path=tmp_path/'pins.json';write_json(path,pins)
    return specs,handoffs,path
