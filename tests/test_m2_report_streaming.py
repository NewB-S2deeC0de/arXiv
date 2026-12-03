"""Memory and adversarial tests: streaming JSON, batch decode, scoped graphs."""
import json
from pathlib import Path
import subprocess
import sys
import time
import psutil
import pytest
import pyarrow as pa
import pyarrow.parquet as pq
from m2_report.manifest import stream_manifest
from m2_report.common import ReportError, SCHEMAS, sha
from m2_report.metrics import histogram, scan_tables
from m2_report.preflight import preflight, RangeSpec
from m2_report.publish import publish, handoff
from test_m2_report_fixtures import four_ranges, remake, pins_for


def run_measured(code, path, budget_mib):
    process=subprocess.Popen([sys.executable,'-c',code,str(path)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    peak=0
    while process.poll() is None:
        try:peak=max(peak,psutil.Process(process.pid).memory_info().rss)
        except psutil.NoSuchProcess:pass
        time.sleep(.02)
    out,err=process.communicate()
    assert process.returncode==0,err+out
    assert peak<budget_mib*1024**2,peak
    print('SAMPLED_CHILD_PEAK_RSS_MIB',round(peak/1024**2,2))
    return out


def test_large_ignored_manifest_bounded_rss(tmp_path):
    # >120 MiB ignored diagnostics and high-cardinality input fingerprints.
    path=tmp_path/'manifest.json'
    base={'schema_version':1,'parser_version':'1.0.0','parser_policy':{'include_partial':False},'validation':{'ok':True}}
    with path.open('wb') as f:
        f.write(json.dumps(base).encode()[:-1]+b',"errors":[')
        entry=json.dumps({'message':'x'*2048,'nested':[1,2,3]}).encode()
        for i in range(65000):f.write((b',' if i else b'')+entry)
        f.write(b'],"input_fingerprints":{')
        for i in range(100000):f.write((b',' if i else b'')+json.dumps(f'ignored-{i}').encode()+b':"'+b'a'*64+b'"')
        f.write(b'}}')
    assert path.stat().st_size>120*1024**2
    code='''import resource,sys,json
from m2_report.manifest import stream_manifest
before=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
m=stream_manifest(sys.argv[1])
after=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
assert m['diagnostic_counts']['errors']==65000
assert len(json.dumps(m))<5000
print(json.dumps({'rss_delta_kib':after-before,'ignored_input_bytes':__import__('os').stat(sys.argv[1]).st_size}))
assert after-before<32*1024, (before,after)
'''
    out=run_measured(code,path,192)
    print('MANIFEST_MEMORY',out.strip())


def test_stream_does_not_use_read_text_or_load(tmp_path,monkeypatch):
    path=tmp_path/'m.json';path.write_text('{"schema_version":1,"parser_version":"1.0.0","parser_policy":{"include_partial":false},"validation":{"ok":true},"errors":[]}')
    def reject(*a,**k):raise AssertionError('whole JSON loader forbidden')
    monkeypatch.setattr(Path,'read_text',reject);monkeypatch.setattr(json,'load',reject)
    assert stream_manifest(path)['schema_version']==1


def test_batch_table_bounded_rss(tmp_path):
    pub='2501.00001';total=100_000
    # 400 MiB decoded content; each 1024-row group gets bounded batch scanning.
    path=tmp_path/'elements.parquet'
    with pq.ParquetWriter(path,SCHEMAS['elements']) as w:
        for offset in range(0,total,1000):
            rows=[{'element_id':f'2501-00001#root{i}','arxiv_id':pub,'kind':'document','content':'x'*4096} for i in range(offset,offset+1000)]
            w.write_table(pa.Table.from_pylist(rows,schema=SCHEMAS['elements']))
    for name in ('hierarchy','bibtex'):pq.write_table(pa.Table.from_pylist([],schema=SCHEMAS[name]),tmp_path/(name+'.parquet'))
    code='''import resource,sys,json
from pathlib import Path
from m2_report.metrics import scan_tables
root=Path(sys.argv[1]);before=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
m=scan_tables(root,{'2501.00001':{'versions_parsed':100000,'elements_after':100000,'elements_before':100000,'bibtex_after':0}},root/'joins.sqlite',batch_size=128)
after=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
assert m['rows']['elements']==100000
assert m['hierarchy']['root_only_versions_unattributed']==100000
print(json.dumps({'rss_delta_kib':after-before,'decoded_content_bytes':409600000}))
assert after-before<96*1024,(before,after)
'''
    out=run_measured(code,tmp_path,224)
    print('TABLE_MEMORY',out.strip())


def test_graph_budget_explicit(tmp_path):
    specs=four_ranges(tmp_path)
    with pytest.raises(ReportError,match='single_version_graph_budget'):
        preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None,graph_nodes=0)


def test_exact_quantiles_and_zero_denominator():
    d=histogram({0:2,10:2});assert d['quantiles']['0.5']==5 and d['mean']==5
    empty=histogram({});assert empty['n']==0 and empty['mean'] is None
    assert all(v is None for v in empty['quantiles'].values())


def test_same_size_mutation_with_restored_mtime(tmp_path):
    import os
    specs=four_ranges(tmp_path);r=preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None)
    path=specs[0].parsed_root/'errors.json';old=path.stat();path.write_bytes(b'{}\n')
    os.utime(path,ns=(old.st_atime_ns,old.st_mtime_ns))
    with pytest.raises(ReportError,match='input_hash_changed_after_preflight'):publish(r,tmp_path/'snapshot')
    assert not (tmp_path/'snapshot/complete.json').exists()


def test_failed_staging_leaves_no_complete(tmp_path,monkeypatch):
    specs=four_ranges(tmp_path);r=preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None)
    import m2_report.publish as module
    def broken(*args):raise OSError('synthetic interrupted publish')
    monkeypatch.setattr(module,'write_json',broken)
    with pytest.raises(OSError):module.publish(r,tmp_path/'snapshot')
    assert not (tmp_path/'snapshot').exists()


def test_stale_pin_blocks_publish(tmp_path):
    specs=four_ranges(tmp_path);pins=pins_for(specs,tmp_path/'pins.json')
    r=preflight(specs,production=False,frozen_confirmed=True,downstream_pins=pins)
    pins.write_text(pins.read_text()+' ')
    with pytest.raises(ReportError,match='lineage_receipt_changed'):publish(r,tmp_path/'snapshot')


def test_tampered_result_blocks_publish(tmp_path):
    specs=four_ranges(tmp_path);r=preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None)
    r['summary']['coverage']['assigned_papers']=100
    with pytest.raises(ReportError,match='stale_or_edited_preflight'):publish(r,tmp_path/'snapshot')


def test_physical_alias_and_scope_overlap(tmp_path):
    specs=four_ranges(tmp_path);alias=tmp_path/'alias';alias.symlink_to(specs[0].parsed_root,target_is_directory=True)
    other=list(specs);other[1]=RangeSpec('other',alias,specs[1].ids)
    from m2_report.preflight import check_specs
    with pytest.raises(ReportError,match='duplicate_physical'):check_specs(other,production=False)
    other=list(specs);other[1]=RangeSpec('other',specs[1].parsed_root,specs[0].ids)
    with pytest.raises(ReportError,match='overlapping_assignments'):check_specs(other,production=False)


def test_disconnected_cycle_with_one_real_root(tmp_path):
    specs=four_ranges(tmp_path);root=specs[0].parsed_root
    elements=pq.read_table(root/'elements.parquet').to_pylist();pub=elements[0]['arxiv_id'];prefix=pub.replace('.','-')
    elements.extend([{'element_id':prefix+'#p1','arxiv_id':pub,'kind':'paragraph','content':'x'},
                     {'element_id':prefix+'#p2','arxiv_id':pub,'kind':'paragraph','content':'y'}])
    edges=pq.read_table(root/'hierarchy.parquet').to_pylist()
    edges.extend([{'arxiv_id':pub,'version':1,'element_id':prefix+'#p1','parent_id':prefix+'#p2'},
                  {'arxiv_id':pub,'version':1,'element_id':prefix+'#p2','parent_id':prefix+'#p1'}])
    pq.write_table(pa.Table.from_pylist(elements,schema=SCHEMAS['elements']),root/'elements.parquet')
    pq.write_table(pa.Table.from_pylist(edges,schema=SCHEMAS['hierarchy']),root/'hierarchy.parquet')
    import csv
    p=root/'coverage.csv'
    with p.open() as f:reader=csv.DictReader(f);header=reader.fieldnames;rows=list(reader)
    rows[0].update(elements_before='6',elements_after='5')
    with p.open('w',newline='') as f:w=csv.DictWriter(f,fieldnames=header);w.writeheader();w.writerows(rows)
    remake(root,manifest_update=lambda m:m['elements'].update(before_dedup=6,after_dedup=5,deduplicated=1))
    with pytest.raises(ReportError,match='cycle_or_disconnected'):
        preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None)
