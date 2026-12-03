import csv
import json
from pathlib import Path
import subprocess
import sys
import pytest
import pyarrow as pa
import pyarrow.parquet as pq
from m2_report.common import ReportError, SCHEMAS, number, privacy, sha, strict_load
from m2_report.preflight import preflight, inventory, production_specs, check_specs, RangeSpec
from m2_report.manifest import stream_manifest
from m2_report.publish import publish, handoff, public_paths, verify_snapshot
from test_m2_report_fixtures import four_ranges, pins_for, remake

@pytest.fixture
def specs(tmp_path):return four_ranges(tmp_path)


def run(specs,**kw):
    return preflight(specs,production=False,frozen_confirmed=True,downstream_pins=None,**kw)


def test_end_to_end_missing_audit_and_source_unchanged(specs,tmp_path):
    original={str(p):sha(p) for s in specs for p in s.parsed_root.iterdir()}
    inv=inventory(specs,production=False)
    assert inv[1]['files']['bibtex_audit.json']['status']=='not_present'
    assert inv[0]['files']['bibtex_audit.json']['status']=='not_checked'
    pins=pins_for(specs,tmp_path/'pins.json')
    result=preflight(specs,production=False,frozen_confirmed=True,downstream_pins=pins)
    assert result['summary']['coverage']['assigned_papers']==8
    assert result['summary']['coverage']['counters']['versions_total']==12
    assert result['summary']['rows']=={'elements':12,'hierarchy':8,'bibtex':4}
    assert result['summary']['coverage']['version_parse_rate']==pytest.approx(2/3)
    assert result['provenance']['downstream_lineage']['status']=='verified'
    assert result['per_range']['range-1']['summary']['evidence']['audit_specific_metrics'] is None
    assert result['per_range']['range-0']['summary']['evidence']['audit']=='not_checked'
    assert result['summary']['dedup']['bibtex_duplicates']==4
    assert result['summary']['coverage']['counters']['bibtex_before']-result['summary']['coverage']['counters']['bibtex_after']==8
    snap=publish(result,tmp_path/'snapshot');verify_snapshot(snap)
    public=handoff(snap,tmp_path/'public')
    assert {p.relative_to(public).as_posix() for p in public.rglob('*') if p.is_file()}==public_paths(s.key for s in specs)
    assert len(list(p for p in public.rglob('*') if p.is_file()))==12
    text=''.join(p.read_text() for p in public.rglob('*') if p.is_file())
    assert 'private title' not in text and 'Synthetic private text' not in text
    assert '2501.00001' not in text and str(tmp_path) not in text
    assert original=={str(p):sha(p) for s in specs for p in s.parsed_root.iterdir()}
    other=run(specs)
    assert other['summary']==result['summary'] and other['distributions']==result['distributions']


def test_no_pipeline_import():
    r=subprocess.run([sys.executable,'-c',"import m2_report.preflight,sys; assert not any(k.startswith(('parser','crawler','matching','standardization')) for k in sys.modules)"],capture_output=True,text=True)
    assert r.returncode==0,r.stderr


def test_production_assignments(tmp_path):
    specs=production_specs(tmp_path)
    check_specs(specs)
    assert all(len(s.ids)==5000 for s in specs)
    assert specs[0].parsed_root==tmp_path/specs[0].key/'parsed'
    assert '2411.03703' in specs[0].ids
    with pytest.raises(ReportError):check_specs([specs[0]]*4)

@pytest.mark.parametrize('name',['manifest.json','elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv'])
def test_missing_required(specs,name):
    (specs[0].parsed_root/name).unlink()
    with pytest.raises(ReportError,match='missing_required'):run(specs)

@pytest.mark.parametrize('field,value',[('sha256','0'*64),('bytes',1),('rows',200)])
def test_output_bindings(specs,field,value):
    p=specs[0].parsed_root/'manifest.json';m=json.loads(p.read_text());m['outputs']['elements'][field]=value;p.write_text(json.dumps(m))
    with pytest.raises(ReportError):run(specs)

@pytest.mark.parametrize('kind',['malformed','truncated','duplicate','unsupported','wrong_parser','bool_schema'])
def test_stream_manifest_rejects(specs,kind):
    p=specs[0].parsed_root/'manifest.json';s=p.read_text()
    if kind=='malformed':s='{'
    if kind=='truncated':s=s[:-3]
    if kind=='duplicate':s=s.replace('"schema_version": 1','"schema_version": 1, "schema_version": 1')
    if kind=='unsupported':s=s.replace('"schema_version": 1','"schema_version": 2')
    if kind=='wrong_parser':s=s.replace('"1.0.0"','"9.0.0"')
    if kind=='bool_schema':s=s.replace('"schema_version": 1','"schema_version": true')
    p.write_text(s)
    with pytest.raises(ReportError):stream_manifest(p)

@pytest.mark.parametrize('bad',[None,True,-1,float('nan'),float('inf'),'2'])
def test_number_invalid(bad):
    with pytest.raises(ReportError):number(bad,integer=True)

@pytest.mark.parametrize('mode',['duplicate','out_of_range','missing','nan_seconds','negative','nonterminal'])
def test_coverage_failures(specs,mode):
    root=specs[0].parsed_root;p=root/'coverage.csv'
    with p.open() as f:reader=csv.DictReader(f);header=reader.fieldnames;rows=list(reader)
    if mode=='duplicate':rows.append(rows[0])
    elif mode=='out_of_range':rows[0]['arxiv_id']='9999.99999'
    elif mode=='missing':rows.pop()
    elif mode=='nan_seconds':rows[0]['seconds']='NaN'
    elif mode=='negative':rows[0]['versions_total']='-1'
    else:rows[0]['versions_parsed']='1';rows[0]['versions_pending']='1'
    with p.open('w',newline='') as f:w=csv.DictWriter(f,fieldnames=header);w.writeheader();w.writerows(rows)
    remake(root)
    with pytest.raises(ReportError):run(specs)

@pytest.mark.parametrize('mode',['duplicate_element','wrong_schema','duplicate_edge','cross_paper','dangling','cycle','bad_parent_version','bad_root','bib_duplicate'])
def test_structural_failures(specs,mode):
    root=specs[0].parsed_root
    name='elements' if mode in ('duplicate_element','wrong_schema') else 'bibtex' if mode=='bib_duplicate' else 'hierarchy'
    table=pq.read_table(root/(name+'.parquet'));rows=table.to_pylist();schema=SCHEMAS[name]
    if mode in ('duplicate_element','duplicate_edge','bib_duplicate'):rows.append(rows[0])
    elif mode=='wrong_schema':schema=pa.schema([pa.field(f.name,f.type,True) for f in schema])
    elif mode=='cross_paper':rows[0]['arxiv_id']='2501.00002'
    elif mode=='dangling':rows[0]['parent_id']='no-such-id'
    elif mode=='cycle':rows[0]['parent_id']=rows[0]['element_id']
    elif mode=='bad_parent_version':rows[1]['parent_id']=rows[0]['parent_id']
    elif mode=='bad_root':rows[0]['element_id']=rows[0]['parent_id']
    pq.write_table(pa.Table.from_pylist(rows,schema=schema),root/(name+'.parquet'));remake(root)
    with pytest.raises(ReportError):run(specs)


def test_corrupted_page(specs):
    p=specs[0].parsed_root/'elements.parquet'
    raw=bytearray(p.read_bytes());raw[8:80]=b'\x00'*72;p.write_bytes(raw);remake(specs[0].parsed_root)
    with pytest.raises((ReportError,OSError)):run(specs)


def test_partial_policy_and_nonterminal(specs):
    p=specs[0].parsed_root/'manifest.json';m=json.loads(p.read_text());m['parser_policy']['include_partial']=True;p.write_text(json.dumps(m))
    with pytest.raises(ReportError,match='incompatible_schema_or_partial_policy'):run(specs)


def test_policy_variation_requires_review(specs):
    p=specs[0].parsed_root/'manifest.json';m=json.loads(p.read_text());m['parser_policy']['policy_fingerprint']='3'*64;p.write_text(json.dumps(m))
    with pytest.raises(ReportError,match='policy_variation'):run(specs)
    assert run(specs,compatible_policy_fingerprints={'1'*64:'reviewed same semantics','3'*64:'reviewed historical implementation'})['summary']['evidence']['core']=='verified'


def test_missing_lineage_vs_mismatch(specs,tmp_path):
    assert run(specs)['provenance']['downstream_lineage']['same_downstream_snapshot'] is None
    path=pins_for(specs,tmp_path/'pins.json');p=json.loads(path.read_text());p['member_m2_sha256']['member-0']['M2/manifest.json']='0'*64;path.write_text(json.dumps(p))
    with pytest.raises(ReportError,match='downstream_lineage_mismatch'):preflight(specs,production=False,frozen_confirmed=True,downstream_pins=path)


def test_schema_and_same_version_relation(specs):
    result=run(specs)
    assert result['per_range']['range-0']['summary']['structure']['hierarchy']['document_roots']==2
    assert result['distributions']['elements_sentence_per_processed_paper']['histogram']==[[0.,4],[1.,4]]
    assert result['distributions']['paper_seconds']['n']==8


def test_safety_and_publish_mutation(specs,tmp_path):
    with pytest.raises(ReportError,match='attestation'):preflight(specs,production=False)
    result=run(specs)
    p=specs[0].parsed_root/'errors.json';p.write_text('different')
    with pytest.raises(ReportError,match='stale_input_receipt'):publish(result,tmp_path/'invalid')
    assert not (tmp_path/'invalid/complete.json').exists()


def test_publish_no_overwrite_and_handoff_guards(specs,tmp_path):
    result=run(specs);dest=publish(result,tmp_path/'snapshot')
    with pytest.raises(ReportError):publish(result,dest)
    with pytest.raises(ReportError):handoff(dest,tmp_path/'public',max_bytes=1)
    assert not (tmp_path/'public').exists()
    public=handoff(dest,tmp_path/'public')
    with pytest.raises(ReportError):handoff(dest,public)
    with pytest.raises(ReportError):handoff(dest,specs[0].parsed_root/'handoff')
    (dest/'summary.json').write_text('changed')
    with pytest.raises(ReportError):handoff(dest,tmp_path/'bad-public')

@pytest.mark.parametrize('value',['/content/drive/MyDrive/private','/home/user/data','person@example.org','2501.00001v2','ghp_'+'x'*30])
def test_privacy(value):
    with pytest.raises(ReportError):privacy(value)


def test_real_zero_and_missing(specs):
    r=run(specs);assert r['distributions']['paper_seconds']['histogram'][0]==[0.,4]
    p=specs[0].parsed_root/'manifest.json';m=json.loads(p.read_text());del m['memory'];p.write_text(json.dumps(m));result=run(specs)
    assert result['per_range']['range-0']['summary']['performance']['peak_rss_bytes'] is None
    assert result['summary']['performance']['rss_ranges_measured']==3


def test_contract_schema_mirror():
    # Import pipeline only in the existing-contract regression test, never tool code.
    from parser.contract import TABLES
    assert TABLES==SCHEMAS


def test_overlap_missing_and_safe_key(specs):
    bad=list(specs);bad[0]=RangeSpec('../escape',specs[0].parsed_root,specs[0].ids)
    with pytest.raises(ReportError,match='unsafe_range_key'):run(bad)


def test_approved_partial_scope(specs):
    # Assigned includes a third paper absent from frozen processed coverage.
    other=list(specs);s=specs[0]
    other[0]=RangeSpec(s.key,s.parsed_root,s.ids|{'2501.00003'},approved_partial=True)
    result=run(other)
    assert result['summary']['coverage']['assigned_papers']==9
    assert result['summary']['coverage']['processed_papers']==8
    assert result['summary']['coverage']['missing_coverage_papers']==1
    assert result['per_range'][s.key]['summary']['coverage']['scope']=='approved_partial'
    assert result['distributions']['paper_seconds']['n']==8  # no invented zero


def test_independent_binding_for_historical_missing_table_output(specs,tmp_path):
    root=specs[0].parsed_root;p=root/'manifest.json';m=json.loads(p.read_text());del m['outputs']['elements'];p.write_text(json.dumps(m))
    with pytest.raises(ReportError,match='unbound_core_file'):run(specs)
    pins=pins_for(specs,tmp_path/'pins.json')
    assert preflight(specs,production=False,frozen_confirmed=True,downstream_pins=pins)['summary']['evidence']['core']=='verified'


def test_population_fingerprint_and_optional_receipt(specs):
    p=specs[0].parsed_root/'manifest.json';m=json.loads(p.read_text());m['fingerprints']['input']='0'*64;p.write_text(json.dumps(m))
    with pytest.raises(ReportError,match='population_fingerprint_mismatch'):run(specs)


def test_large_audit_is_stat_only(specs,monkeypatch):
    old=Path.open
    def guarded(path,*a,**kw):
        if path.name=='bibtex_audit.json':raise AssertionError('audit must not be opened')
        return old(path,*a,**kw)
    monkeypatch.setattr(Path,'open',guarded)
    assert run(specs)['summary']['evidence']['audit_specific_metrics'] is None


def change_empty_status(spec, **updates):
    root=spec.parsed_root;p=root/'coverage.csv'
    with p.open() as f:reader=csv.DictReader(f);header=reader.fieldnames;rows=list(reader)
    rows[1].update({k:str(v) for k,v in updates.items()})
    with p.open('w',newline='') as f:w=csv.DictWriter(f,fieldnames=header);w.writeheader();w.writerows(rows)
    remake(root,manifest_update=lambda m:m['versions'].update({k:sum(int(row[k]) for row in rows) for k in m['versions']}))


def test_partial_version_is_separate_from_empty(specs):
    change_empty_status(specs[0],versions_empty=0,versions_partial=1)
    r=run(specs)
    assert r['summary']['coverage']['counters']['versions_partial']==1
    assert r['summary']['coverage']['counters']['versions_empty']==3
    assert r['summary']['rows']['elements']==12


def test_group_ratio_uses_counts_not_range_means(specs):
    change_empty_status(specs[0],versions_total=3,versions_empty=3)
    r=run(specs)
    assert r['summary']['coverage']['version_parse_rate']==pytest.approx(8/14)
    rates=[p['summary']['coverage']['version_parse_rate'] for p in r['per_range'].values()]
    assert r['summary']['coverage']['version_parse_rate']!=pytest.approx(sum(rates)/4)


def test_detect_changed_file_during_scan(specs,monkeypatch):
    import importlib
    module=importlib.import_module('m2_report.preflight');original=module.scan_tables
    def changed(root,*args,**kwargs):
        result=original(root,*args,**kwargs)
        (root/'errors.json').write_text('mutated during scan')
        return result
    monkeypatch.setattr(module,'scan_tables',changed)
    with pytest.raises(ReportError,match='input_changed_during_preflight'):run(specs)


def test_handoff_failed_copy_has_no_output(specs,tmp_path,monkeypatch):
    import importlib
    module=importlib.import_module('m2_report.publish')
    snap=publish(run(specs),tmp_path/'snapshot')
    def badcopy(source,destination):Path(destination).write_text('corrupted copy')
    monkeypatch.setattr(module.shutil,'copyfile',badcopy)
    with pytest.raises(ReportError,match='handoff_readback_mismatch'):handoff(snap,tmp_path/'handoff')
    assert not (tmp_path/'handoff').exists()


def test_multiple_parents_same_version(specs):
    root=specs[0].parsed_root;rows=pq.read_table(root/'hierarchy.parquet').to_pylist()
    row=dict(rows[1]);row['version']=1;rows.append(row)
    pq.write_table(pa.Table.from_pylist(rows,schema=SCHEMAS['hierarchy']),root/'hierarchy.parquet');remake(root)
    with pytest.raises(ReportError,match='multiple_parents_in_version'):run(specs)


def test_row_group_budget_before_decode(specs):
    from m2_report.metrics import scan_tables
    from m2_report.common import coverage
    root=specs[0].parsed_root;rows,_=coverage(root/'coverage.csv',specs[0].ids)
    with pytest.raises(ReportError,match='row_group_decode_budget'):
        scan_tables(root,rows,root.parent/'budget.sqlite',row_group_bytes=1)

@pytest.mark.parametrize('value',[2024.12345,1234.5678,2501.00001])
def test_numeric_privacy_roundtrip(specs,tmp_path,value):
    for spec in specs:
        remake(spec.parsed_root,manifest_update=lambda m:m['timing'].update(elapsed_seconds=value))
    result=run(specs)
    # Exact, realistic 20,000-observation histogram; no rounding or downsampling.
    result['distributions']['numeric_regression']={'histogram':[[value,20000]],'n':20000,'mean':value}
    from m2_report.publish import seal
    result['seal']=seal(result)
    snapshot=publish(result,tmp_path/'snapshot')
    public=handoff(snapshot,tmp_path/'public')
    assert strict_load(public/'distributions.json')['numeric_regression']['mean']==value
    assert len(list(public.rglob('*.json')))==11

@pytest.mark.parametrize('obj',[{'2501.00001':'safe'},{'value':'2501.00001v2'},{'value':'/tmp/private'},{'value':'a@example.org'},{'value':'ghp_'+'x'*30},{'access_token':'x'*30}])
def test_json_privacy_strings(obj):
    from m2_report.common import privacy_json
    with pytest.raises(ReportError):privacy_json(obj)

@pytest.mark.parametrize('total',[1,3])
def test_manifest_contradictory_total(specs,total):
    remake(specs[0].parsed_root,manifest_update=lambda m:m.update(papers_total=total))
    with pytest.raises(ReportError,match='manifest_total_mismatch'):run(specs)


def test_policy_gate_before_scan(specs,monkeypatch):
    remake(specs[0].parsed_root,manifest_update=lambda m:m['parser_policy'].update(policy_fingerprint='3'*64))
    monkeypatch.setattr('m2_report.preflight.scan_tables',lambda *a,**k:pytest.fail('expensive scan reached'))
    with pytest.raises(ReportError,match='range-0.*3333'):run(specs)


def test_sparse_versions_are_not_historical_membership(specs):
    root=specs[0].parsed_root
    rows=pq.read_table(root/'hierarchy.parquet').to_pylist()
    for row in rows:row['version']+=997
    pq.write_table(pa.Table.from_pylist(rows,schema=SCHEMAS['hierarchy']),root/'hierarchy.parquet')
    remake(root)
    assert run(specs)['summary']['evidence']['version_key_membership']=='unavailable'


def test_rename_fallback(specs,tmp_path,monkeypatch):
    def reject(*args):raise OSError('FUSE rename unsupported')
    monkeypatch.setattr(Path,'rename',reject)
    snapshot=publish(run(specs),tmp_path/'snapshot')
    verify_snapshot(snapshot)
    handoff(snapshot,tmp_path/'public')


def test_final_readback_mutation(specs,tmp_path,monkeypatch):
    import m2_report.publish as module
    original=module.atomic_new
    def mutate(staged,destination):
        original(staged,destination)
        (destination/'summary.json').write_text('{}')
    monkeypatch.setattr(module,'atomic_new',mutate)
    with pytest.raises(ReportError,match='checksum'):publish(run(specs),tmp_path/'snapshot')
    assert not (tmp_path/'snapshot').exists()


def test_lineage_gate_before_scan(specs,tmp_path,monkeypatch):
    pins=pins_for(specs,tmp_path/'pins.json')
    remake(specs[0].parsed_root,manifest_update=lambda m:m.update(generated_at='changed'))
    monkeypatch.setattr('m2_report.preflight.scan_tables',lambda *a,**k:pytest.fail('expensive scan reached'))
    with pytest.raises(ReportError,match='downstream_lineage_mismatch'):
        preflight(specs,production=False,frozen_confirmed=True,downstream_pins=pins)


def test_not_read_only_m1_rejected(specs):
    remake(specs[0].parsed_root,manifest_update=lambda m:m.update(read_only_m1=False))
    with pytest.raises(ReportError,match='manifest_not_read_only_m1'):run(specs)


def test_metadata_inspection_invalidated(specs):
    rows=inventory(specs,production=False,inspect_manifests=True)
    assert rows[0]['manifest']['fields']['papers_total']==2
    remake(specs[0].parsed_root,manifest_update=lambda m:m.update(papers_total=3))
    with pytest.raises(ReportError,match='manifest_total_mismatch'):run(specs)

@pytest.mark.parametrize('bad',['2501.00001v2','/tmp/private','person@example.org','ghp_'+'x'*30])
def test_publish_rejects_private_string(specs,tmp_path,bad):
    from m2_report.publish import seal
    result=run(specs);result['summary']['unsafe']=bad;result['seal']=seal(result)
    with pytest.raises(ReportError,match='private_content'):publish(result,tmp_path/'snapshot')
    assert not (tmp_path/'snapshot').exists()


def test_handoff_final_mutation(specs,tmp_path,monkeypatch):
    import m2_report.publish as module
    snapshot=publish(run(specs),tmp_path/'snapshot')
    original=module.atomic_new
    def mutate(staged,destination):
        original(staged,destination)
        (destination/'summary.json').write_text('{}')
    monkeypatch.setattr(module,'atomic_new',mutate)
    with pytest.raises(ReportError,match='handoff_final_readback'):handoff(snapshot,tmp_path/'public')
    assert not (tmp_path/'public').exists()
