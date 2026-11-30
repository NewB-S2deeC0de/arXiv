import csv
import json
import shutil
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from crawler import report_preflight as rp
from crawler.storage import digest


def write_csv(path, rows):
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader(); writer.writerows(rows)


@pytest.fixture
def four(tmp_path, monkeypatch):
    specs = []
    bounds = {}
    for index, key in enumerate(rp.RANGES):
        month = f'2025-{index+1:02d}'
        bounds[key] = (month, 1, month, index+1)
        ids = rp.generate_ids(month, 1, month, index+1)
        root = tmp_path / key
        export = root / 'exports/final'; export.mkdir(parents=True)
        rows = [dict(arxiv_id=i, discovery_status='succeeded', metadata_exported='True', reference_count=str(index)) for i in ids]
        write_csv(export / 'paper_metrics.csv', rows)
        write_csv(export / 'version_metrics.csv', [dict(arxiv_id=i, version=1, metadata_status='succeeded',
            source_status='no_tex' if index == 0 else 'succeeded', references_status='succeeded',
            compressed_bytes=10*(index+1), unpacked_bytes=20*(index+1), kept_bytes=5*(index+1)) for i in ids])
        tables = {
            'papers.parquet': [dict(arxiv_id=i, discovery_status='succeeded') for i in ids],
            'references.parquet': [dict(arxiv_id=i, ref_arxiv_id=f'2401.{n+1:05d}') for i in ids for n in range(index)],
            'version_references.parquet': [dict(arxiv_id=i, ref_arxiv_id=f'2401.{n+1:05d}', version=1) for i in ids for n in range(index)],
            'reference_snapshots.parquet': [dict(arxiv_id=i, version=v, status='succeeded', reference_count=index) for i in ids for v in (0,1)],
        }
        for name, schema in rp.SCHEMAS.items():
            pq.write_table(pa.Table.from_pylist(tables[name], schema=schema), export / name)
        (export / 'run_metrics.json').write_text(json.dumps([dict(run_id=f'run{index}', wall_seconds=10*(index+1))]))
        (export / 'reference_conflicts.json').write_text('[]')
        manifest = dict(schema_version=3, run_id='final', assigned_ids=len(ids), papers=len(ids),
            references=len(ids)*index, version_reference_links=len(ids)*index,
            version_snapshots=len(ids), version_snapshots_missing=0,
            version_snapshots_empty=len(ids) if index==0 else 0,
            missing_reference_snapshots=0, valid_empty_reference_snapshots=len(ids) if index==0 else 0,
            missing_expected_jobs=0, input_fingerprint=rp.fingerprint(sorted(ids)),
            schema_fingerprint=__import__('hashlib').sha256(''.join(str(s) for s in rp.SCHEMAS.values()).encode()).hexdigest(),
            contributing_run_ids=[f'run{index}'], config_fingerprint=f'config{index}')
        manifest['checksums']={p.name:digest(p) for p in export.iterdir()}
        (export / 'manifest.json').write_text(json.dumps(manifest))
        (root / 'completed.json').write_text(json.dumps(dict(completed_at='2026-01-01T00:00:00+00:00', expected_papers=len(ids))))
        specs.append(dict(key=key, runtime=root, range=dict(start_month=month,start_id=1,end_month=month,end_id=index+1), authority='synthetic fixture'))
    monkeypatch.setattr(rp, 'RANGES', bounds)
    return specs


def check(specs):
    return rp.preflight(specs, expected_total=10, frozen_confirmed=True)


def edit_manifest(spec, change):
    path = Path(spec['runtime']) / 'exports/final/manifest.json'
    m = json.loads(path.read_text()); change(m); path.write_text(json.dumps(m))


def rehash(spec, name):
    export = Path(spec['runtime']) / 'exports/final'
    edit_manifest(spec, lambda m: m['checksums'].update({name:digest(export/name)}))


def test_four_weighted_publication_reproducible(four, tmp_path):
    assert check(four)['ready']
    kwargs = dict(expected_total=10, frozen_confirmed=True, code_root=Path(__file__).parents[1])
    a = rp.publish(four, tmp_path/'reports', **kwargs)
    b = rp.publish(four, tmp_path/'reports', **kwargs)
    assert (a/'summary.json').read_bytes() == (b/'summary.json').read_bytes()
    summary = rp.read_json(a/'summary.json')
    assert summary['source']['mean_compressed_bytes'] == 30
    assert summary['references']['mean_per_successful_version'] == 2
    assert summary['coverage']['source_coverage_rate'] == 1
    assert summary['coverage']['tex_availability_rate'] == .9
    assert summary['performance']['active_wall_seconds'] == 100
    assert summary['performance']['rss_peak_bytes'] is None
    assert summary['references']['legacy_snapshots_excluded'] == 10
    assert rp.verify_snapshot(a)['complete']
    names = rp.handoff(a,tmp_path/'public')
    assert 'audit.json' not in names
    assert len(names) == 12
    assert str(tmp_path) not in (a/'provenance.json').read_text()
    with pytest.raises(ValueError,match='already exists'):
        rp.handoff(a,tmp_path/'public')


@pytest.mark.parametrize('fault', ['schema','fingerprint','checksum','unsafe','missing_checksum','counter','missing_file','malformed','duplicate_row','pending','duplicate_version','snapshot_missing','active','completion','ambiguous','corrupt_override'])
def test_rejections(four, fault):
    spec=four[0]; root=Path(spec['runtime']); export=root/'exports/final'
    if fault=='schema': edit_manifest(spec,lambda m:m.update(schema_version=2))
    elif fault=='fingerprint': edit_manifest(spec,lambda m:m.update(input_fingerprint='wrong'))
    elif fault=='checksum': (export/'reference_conflicts.json').write_text('[1]')
    elif fault=='unsafe': edit_manifest(spec,lambda m:m['checksums'].update({'../secret':'x'}))
    elif fault=='missing_checksum': edit_manifest(spec,lambda m:m['checksums'].pop('version_metrics.csv'))
    elif fault=='counter': edit_manifest(spec,lambda m:m.update(papers=7))
    elif fault=='missing_file': (export/'papers.parquet').unlink()
    elif fault=='malformed': (export/'manifest.json').write_text('{')
    elif fault=='duplicate_row':
        p=export/'paper_metrics.csv'; lines=p.read_text().splitlines(True); p.write_text(''.join(lines+[lines[1]])); rehash(spec,p.name)
    elif fault=='pending':
        p=export/'paper_metrics.csv'; p.write_text(p.read_text().replace('succeeded','pending')); rehash(spec,p.name)
    elif fault=='duplicate_version':
        p=export/'version_metrics.csv'; lines=p.read_text().splitlines(True); p.write_text(''.join(lines+[lines[1]])); rehash(spec,p.name)
    elif fault=='snapshot_missing':
        p=export/'reference_snapshots.parquet'; pq.write_table(pa.Table.from_pylist([],schema=rp.SNAPSHOT_SCHEMA),p); rehash(spec,p.name)
    elif fault=='active':
        (root/'progress').mkdir(); (root/'progress/active_run.json').write_text('{}')
    elif fault=='completion': (root/'completed.json').write_text('{"expected_papers":99}')
    elif fault=='ambiguous': shutil.copytree(export,export.parent/'other')
    elif fault=='corrupt_override':
        spec['export']='final'; (export/'manifest.json').write_text('{}')
    audit=check(four)
    assert not audit['ready'] and audit['errors']


def test_selection_and_no_fallback(four):
    export=Path(four[0]['runtime'])/'exports/final'
    shutil.copytree(export,export.parent/'broken')
    (export.parent/'broken/manifest.json').write_text('{}')
    assert not check(four)['ready']
    four[0]['export']='final'
    assert check(four)['ready']


def test_identity_and_assignment(four):
    with pytest.raises(ValueError,match='four'):
        check(four[:3])
    old=four[1]['runtime']; four[1]['runtime']=four[0]['runtime']
    with pytest.raises(ValueError,match='Duplicate physical'):
        check(four)
    four[1]['runtime']=old
    four[0]['range']['end_id']=2
    assert not check(four)['ready']


def test_failure_does_not_publish(four,tmp_path,monkeypatch):
    def fail(*a,**kw): raise RuntimeError('injected')
    monkeypatch.setattr(rp,'prepare_combined_report',fail)
    with pytest.raises(RuntimeError,match='injected'):
        rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    assert not list((tmp_path/'out').rglob('complete.json'))
    assert not list((tmp_path/'out').rglob('summary.json'))


def test_cross_month_requires_authority():
    with pytest.raises(ValueError,match='monthly_end_ids'):
        rp.generate_ids('2024-10',23025,'2024-11',3798)
    assert rp.generate_ids('2024-10',2,'2024-11',2,{'2024-10':3}) == ['2410.00002','2410.00003','2411.00001','2411.00002']


def test_notebook_clean_and_valid():
    nb=json.loads((Path(__file__).parents[1]/'notebooks/prepare_m1_report.ipynb').read_text())
    for cell in nb['cells']:
        if cell['cell_type']=='code':
            assert cell['outputs']==[] and cell['execution_count'] is None
            compile(''.join(cell['source']),'<notebook>','exec')
    try:
        import nbformat
    except ImportError:
        return
    nbformat.validate(nb)


def test_duplicate_runs_and_missing_runtime(four):
    first=Path(four[0]['runtime'])/'exports/final'
    second=Path(four[1]['runtime'])/'exports/final'
    (second/'run_metrics.json').write_bytes((first/'run_metrics.json').read_bytes())
    rehash(four[1],'run_metrics.json')
    edit_manifest(four[1],lambda m:m.update(contributing_run_ids=['run0']))
    assert any('Duplicate run IDs' in e for e in check(four)['errors'])
    four[0]['runtime']=Path(four[0]['runtime'])/'inaccessible-shortcut'
    assert rp.inventory(four)[0]['state']=='inaccessible'
    with pytest.raises(FileNotFoundError): check(four)


def test_wrong_cross_month_assignment(four,monkeypatch):
    key=four[0]['key']
    monkeypatch.setitem(rp.RANGES,key,('2024-10',23025,'2024-11',3798))
    four[0]['range']=dict(start_month='2024-10',start_id=23025,end_month='2024-11',end_id=3798,
                          monthly_end_ids={'2024-10':24000})
    assert not check(four)['ready']


def test_missing_reference_is_not_empty_success(four):
    path=Path(four[0]['runtime'])/'exports/final/reference_snapshots.parquet'
    rows=pq.read_table(path).to_pylist()
    rows[-1]['reference_count']=None
    pq.write_table(pa.Table.from_pylist(rows,schema=rp.SNAPSHOT_SCHEMA),path)
    rehash(four[0],path.name)
    assert 'Snapshot status/count inconsistent' in str(check(four)['ranges'][0]['candidates'])


def test_overlapping_assignment(four,monkeypatch):
    # Both assignments intentionally made identical; exports must not be counted twice.
    src=Path(four[0]['runtime'])/'exports/final'
    dst=Path(four[1]['runtime'])/'exports/final'
    shutil.rmtree(dst); shutil.copytree(src,dst)
    four[1]['range']=dict(four[0]['range'])
    monkeypatch.setitem(rp.RANGES,four[1]['key'],rp.RANGES[four[0]['key']])
    (Path(four[1]['runtime'])/'completed.json').write_bytes((Path(four[0]['runtime'])/'completed.json').read_bytes())
    assert 'Overlapping assigned IDs' in str(check(four)['errors'])


def test_input_changes_during_aggregation_preserve_prior(four,tmp_path,monkeypatch):
    kwargs=dict(expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    prior=rp.publish(four,tmp_path/'out',**kwargs)
    before=(prior/'complete.json').read_bytes()
    original=rp.prepare_combined_report
    def mutate(*args,**kw):
        result=original(*args,**kw)
        (Path(four[0]['runtime'])/'completed.json').write_text('{}')
        return result
    monkeypatch.setattr(rp,'prepare_combined_report',mutate)
    with pytest.raises(ValueError,match='Runtime changed'):
        rp.publish(four,tmp_path/'out',**kwargs)
    assert (prior/'complete.json').read_bytes()==before
    assert len(list((tmp_path/'out').rglob('complete.json')))==1


def test_private_handoff_rejected(four,tmp_path):
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    path=snapshot/'provenance.json'
    provenance=rp.read_json(path); provenance['private']='user@example.com'
    path.write_text(json.dumps(provenance))
    marker=rp.read_json(snapshot/'complete.json'); marker['checksums'][path.name]=digest(path)
    (snapshot/'complete.json').write_text(json.dumps(marker))
    with pytest.raises(ValueError,match='private content'):
        rp.handoff(snapshot,tmp_path/'public')
    assert not (tmp_path/'public').exists()


@pytest.mark.parametrize('name', ['manifest.json','reference_conflicts.json','reference_snapshots.parquet','paper_metrics.csv'])
def test_corrupt_required_inputs(four,name):
    path=Path(four[0]['runtime'])/'exports/final'/name
    path.write_text('not a valid input')
    if name!='manifest.json': rehash(four[0],name)
    # reference_conflicts is a required JSON input even though aggregation does not consume it.
    assert not check(four)['ready']


def test_completion_nonterminal_evidence_blocks(four):
    path=Path(four[0]['runtime'])/'completed.json'
    marker=rp.read_json(path)
    marker['status_counts']={'source':{'pending':1}}
    path.write_text(json.dumps(marker))
    assert not check(four)['ready']


def test_null_denominator_and_real_zero():
    summary={'coverage':dict(assigned_papers=0,exported_papers=0,paper_export_rate=None,
        metadata_versions_total=0,metadata_versions_succeeded=0,metadata_version_success_rate=None,
        source_versions_total=0,source_coverage_rate=None,tex_availability_rate=None,
        reference_versions_total=0,reference_versions_succeeded=0,reference_version_success_rate=None,
        discovery_status={},metadata_status={},source_status={},reference_status={}),
        'references':dict(mean_per_successful_version=0,successful_version_sample_count=1),
        'performance':dict(paper_observed_span_mean_seconds=None,paper_observed_span_sample_count=0)}
    rp.validate_aggregates(summary,dict(references_per_successful_version=[0],paper_observed_spans_seconds=[]))
    summary['coverage']['paper_export_rate']=0
    with pytest.raises(ValueError,match='ratio mismatch'):
        rp.validate_aggregates(summary,dict(references_per_successful_version=[0],paper_observed_spans_seconds=[]))


def test_terminal_not_found_preserves_missing_and_empty(four, tmp_path):
    spec = four[0]
    export = Path(spec['runtime'])/'exports/final'
    paper = rp.generate_ids(**spec['range'])[0]
    write_csv(export/'version_metrics.csv', [dict(arxiv_id=paper, version=v,
        metadata_status='succeeded', source_status='not_found' if v<=20 else 'succeeded',
        references_status='not_found' if v<=2 else 'succeeded',
        compressed_bytes='' if v<=20 else '10', unpacked_bytes='' if v<=20 else '20',
        kept_bytes='' if v<=20 else '5') for v in range(1,23)])
    rows = [dict(arxiv_id=paper, version=v, status='not_found' if 1<=v<=2 else 'succeeded',
                 reference_count=None if 1<=v<=2 else 0) for v in range(23)]
    pq.write_table(pa.Table.from_pylist(rows,schema=rp.SNAPSHOT_SCHEMA),export/'reference_snapshots.parquet')
    for name in ('version_metrics.csv','reference_snapshots.parquet'): rehash(spec,name)
    edit_manifest(spec,lambda m:m.update(version_snapshots=20,version_snapshots_missing=2,version_snapshots_empty=20))
    assert check(four)['ready']
    summary=rp.prepare_report(export,[spec['runtime']],tmp_path/'single')
    assert summary['coverage']['source_status']=={'not_found':20,'succeeded':2}
    assert summary['coverage']['reference_status']=={'not_found':2,'succeeded':20}
    assert summary['coverage']['source_coverage_rate']==2/22
    assert summary['coverage']['reference_version_success_rate']==20/22
    assert summary['references']['successful_version_sample_count']==20
    assert summary['references']['mean_per_successful_version']==0
    assert summary['references']['legacy_snapshots_excluded']==1


def set_runs(spec, runs):
    path=Path(spec['runtime'])/'exports/final/run_metrics.json'
    path.write_text(json.dumps(runs))
    rehash(spec,path.name)
    edit_manifest(spec,lambda m:m.update(contributing_run_ids=[r['run_id'] for r in runs]))


def local_receipt(spec, *, checkpoint=False, resources=None):
    root=Path(spec['runtime'])
    run=rp.read_json(root/'exports/final/run_metrics.json')[0]
    directory=root/'metrics'/run['run_id']; directory.mkdir(parents=True,exist_ok=True)
    (directory/('checkpoint.json' if checkpoint else 'summary.json')).write_text(json.dumps(run))
    if resources is not None: write_csv(directory/'resources.csv',resources)
    return directory


def test_cumulative_waits_are_not_report_measurements(four,tmp_path):
    spec=four[0]
    set_runs(spec,[dict(run_id=f'r{i}',wall_seconds=10,api_wait_seconds={'total_rate_limit_seconds':value})
                   for i,value in enumerate((1,2,4))])
    summary=rp.prepare_report(Path(spec['runtime'])/'exports/final',[spec['runtime']],tmp_path/'out')
    assert summary['performance']['api_wait_seconds']['total_rate_limit_seconds'] is None
    assert summary['performance']['api_wait_seconds']['effective_crawler_seconds'] is None
    assert summary['performance']['effective_crawler_throughput_per_hour'] is None
    assert not summary['performance']['api_wait_coverage_complete']
    assert len(summary['provenance']['wait_event_evidence'])==3


@pytest.mark.parametrize('checkpoint', [False,True])
def test_resource_intervals_require_samples_and_allow_checkpoint(four,tmp_path,checkpoint):
    spec=four[0]; export=Path(spec['runtime'])/'exports/final'
    local_receipt(spec,checkpoint=checkpoint)
    summary=rp.prepare_report(export,[spec['runtime']],tmp_path/'missing')
    assert summary['provenance']['run_ids_with_local_receipts']==['run0']
    assert summary['provenance']['run_ids_without_local_resources']==['run0']
    assert summary['performance']['rss_time_weighted_mean_bytes'] is None
    local_receipt(spec,checkpoint=checkpoint,resources=[dict(elapsed_seconds=0,rss_bytes=100),
                                                       dict(elapsed_seconds=5,rss_bytes=200)])
    summary=rp.prepare_report(export,[spec['runtime']],tmp_path/'measured')
    assert summary['provenance']['run_ids_without_local_resources']==[]
    assert summary['performance']['rss_sampled_seconds']==5
    assert summary['performance']['rss_time_weighted_mean_bytes']==100
    assert summary['performance']['resource_sample_count']==2


@pytest.mark.parametrize('all_missing', [False,True])
def test_partial_and_all_missing_wall_time(four,tmp_path,all_missing):
    for index,spec in enumerate(four):
        if index==0 or all_missing:
            set_runs(spec,[dict(run_id=f'run{index}')])
    parts=[(Path(s['runtime'])/'exports/final',s['runtime']) for s in four]
    summary=rp.prepare_combined_report(parts,tmp_path/'out')
    p=summary['performance']
    assert p['active_wall_seconds']==(None if all_missing else 90)
    assert p['wall_time_measured_sessions']==(0 if all_missing else 3)
    assert not p['wall_time_coverage_complete']
    assert p['mean_active_seconds_per_assigned_paper'] is None
    assert len(p['wall_time_missing_run_ids'])==(4 if all_missing else 1)


@pytest.mark.parametrize('value', [-1,float('nan'),float('inf')])
@pytest.mark.parametrize('field', ['wall_seconds','rss_peak_bytes','disk_observed_peak_bytes','resource','paper'])
def test_invalid_measurements_and_timing_keys(four,tmp_path,value,field):
    spec=four[0]; export=Path(spec['runtime'])/'exports/final'
    if field in ('wall_seconds','rss_peak_bytes','disk_observed_peak_bytes'):
        set_runs(spec,[dict(run_id='run0',**{field:value})])
    else:
        directory=local_receipt(spec)
        if field=='resource': write_csv(directory/'resources.csv',[dict(elapsed_seconds=0,rss_bytes=value)])
        else: write_csv(directory/'paper_metrics.csv',[dict(arxiv_id=rp.generate_ids(**spec['range'])[0],run_id='run0',elapsed_seconds=value)])
    with pytest.raises(ValueError,match='Invalid nonnegative'):
        rp.prepare_report(export,[spec['runtime']],tmp_path/'out')


def test_paper_timing_outside_assignment_rejected(four,tmp_path):
    spec=four[0]; directory=local_receipt(spec)
    write_csv(directory/'paper_metrics.csv',[dict(arxiv_id='9912.00001',run_id='run0',elapsed_seconds=1)])
    with pytest.raises(ValueError,match='timing identity'):
        rp.prepare_report(Path(spec['runtime'])/'exports/final',[spec['runtime']],tmp_path/'out')


@pytest.mark.parametrize('fault', ['checksum','file','extra_range','extra_json','symlink'])
def test_handoff_requires_exact_verified_inventory(four,tmp_path,fault):
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    name=f"per_range/{four[0]['key']}/summary.json"
    if fault=='checksum':
        marker=rp.read_json(snapshot/'complete.json'); marker['checksums'].pop(name)
        (snapshot/'complete.json').write_text(json.dumps(marker))
    elif fault=='file': (snapshot/name).unlink()
    elif fault=='extra_range': (snapshot/'per_range/unknown').mkdir()
    elif fault=='extra_json': (snapshot/'per_range'/four[0]['key']/'extra.json').write_text('{}')
    elif fault=='symlink':
        path=snapshot/name; data=path.read_bytes(); path.unlink()
        outside=tmp_path/'outside.json'; outside.write_bytes(data); path.symlink_to(outside)
    with pytest.raises((ValueError,OSError)):
        rp.handoff(snapshot,tmp_path/'public')
    assert not (tmp_path/'public').exists()


def test_handoff_source_change_after_verification(four,tmp_path,monkeypatch):
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    original=rp.verify_snapshot
    def change(path):
        marker=original(path)
        (Path(path)/'summary.json').write_text('{}')
        return marker
    monkeypatch.setattr(rp,'verify_snapshot',change)
    with pytest.raises(ValueError,match='changed after verification'):
        rp.handoff(snapshot,tmp_path/'public')
    assert not (tmp_path/'public').exists()


def test_handoff_uses_marker_for_copied_bytes(four,tmp_path,monkeypatch):
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    original=rp.shutil.copyfile
    def change(src,dst,*args,**kwargs):
        result=original(src,dst,*args,**kwargs)
        if Path(dst).name=='summary.json': (snapshot/'summary.json').write_text('{}')
        return result
    monkeypatch.setattr(rp.shutil,'copyfile',change)
    names=rp.handoff(snapshot,tmp_path/'public')
    assert 'summary.json' in names
    assert (tmp_path/'public/summary.json').read_bytes()!=(snapshot/'summary.json').read_bytes()


def test_override_does_not_scan_unselected_export(four,monkeypatch):
    spec=four[0]; export=Path(spec['runtime'])/'exports/final'
    shutil.copytree(export,export.parent/'other')
    spec['export']='final'
    original=rp.validate_candidate
    def check_only_selected(path,*args,**kwargs):
        assert Path(path).name=='final'
        return original(path,*args,**kwargs)
    monkeypatch.setattr(rp,'validate_candidate',check_only_selected)
    audit=check(four)
    assert audit['ready']
    assert audit['ranges'][0]['candidates'][1]['state']=='not_validated'


def test_publish_reuses_preflight_and_per_range(four,tmp_path,monkeypatch):
    audit=check(four)
    def no_rescan(*args,**kwargs): raise AssertionError('repeated preflight')
    monkeypatch.setattr(rp,'preflight',no_rescan)
    import crawler.m1_report as reporting
    monkeypatch.setattr(reporting,'prepare_report',no_rescan)
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,
                        code_root=Path(__file__).parents[1],preflight_audit=audit)
    assert rp.verify_snapshot(snapshot)['complete']
    four[0]['authority']='changed request'
    with pytest.raises(ValueError,match='request changed'):
        rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,
                   code_root=Path(__file__).parents[1],preflight_audit=audit)


def test_cached_preflight_rejects_nested_spec_change(four,tmp_path):
    audit=check(four)
    four[0]['range']['monthly_end_ids']={'2025-01':10}
    with pytest.raises(ValueError,match='request changed'):
        rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,
                   code_root=Path(__file__).parents[1],preflight_audit=audit)


def test_checkpoint_wall_seconds_are_not_complete_system_time(four,tmp_path):
    spec=four[0]
    set_runs(spec,[dict(run_id='run0',wall_seconds=5,incomplete=True)])
    local_receipt(spec,checkpoint=True,resources=[dict(elapsed_seconds=0,rss_bytes=10),dict(elapsed_seconds=5,rss_bytes=20)])
    summary=rp.prepare_report(Path(spec['runtime'])/'exports/final',[spec['runtime']],tmp_path/'single')
    assert summary['performance']['active_wall_seconds']==5
    assert summary['performance']['wall_time_incomplete_run_ids']==['run0']
    assert summary['performance']['mean_active_seconds_per_assigned_paper'] is None
    assert summary['performance']['rss_sampled_seconds']==5


def test_cached_preflight_rechecks_changed_export(four,tmp_path):
    audit=check(four)
    path=Path(four[0]['runtime'])/'exports/final/paper_metrics.csv'
    path.write_text(path.read_text()+'broken\n')
    with pytest.raises(ValueError,match='checksum mismatch'):
        rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,
                   code_root=Path(__file__).parents[1],preflight_audit=audit)
    assert not list((tmp_path/'out').rglob('complete.json'))


def test_failed_handoff_copy_removes_only_new_destination(four,tmp_path,monkeypatch):
    snapshot=rp.publish(four,tmp_path/'out',expected_total=10,frozen_confirmed=True,code_root=Path(__file__).parents[1])
    original=rp.shutil.copyfile
    def fail(src,dst,*args,**kwargs):
        if Path(dst).is_relative_to(tmp_path/'public'):
            raise OSError('injected handoff copy failure')
        return original(src,dst,*args,**kwargs)
    monkeypatch.setattr(rp.shutil,'copyfile',fail)
    with pytest.raises(OSError,match='injected'):
        rp.handoff(snapshot,tmp_path/'public')
    assert not (tmp_path/'public').exists()
    assert rp.verify_snapshot(snapshot)['complete']


@pytest.mark.parametrize('field', ['elapsed_seconds', 'seconds', 'event_object'])
@pytest.mark.parametrize('invalid', [-1, float('nan'), 'bad', None, []])
def test_malformed_wait_logs_do_not_abort_report(four, tmp_path, field, invalid):
    spec = four[0]; root = Path(spec['runtime'])
    path = root/'logs/run0/events.jsonl'; path.parent.mkdir(parents=True)
    base = dict(run_id='run0', service='arxiv', wait_category='rate_limit', reason='retry',
                job=[rp.generate_ids(**spec['range'])[0], 0, 'discovery', 0])
    events = [dict(base, event='waiting', elapsed_seconds=0),
              dict(base, event='wait_end', elapsed_seconds=2, seconds=2)]
    if field == 'event_object':
        events[1] = invalid
    else:
        events[1][field] = invalid
    path.write_text(''.join(json.dumps(e)+'\n' for e in events))
    set_runs(spec, [dict(run_id='run0', wall_seconds=10, incomplete=False,
        wait_events_coverage=dict(complete=True, unit='seconds', event_count=2, sha256=digest(path)))])
    local_receipt(spec)
    summary = rp.prepare_report(root/'exports/final', [root], tmp_path/'single')
    assert summary['performance']['api_wait_seconds']['total_rate_limit_seconds'] is None
    assert not summary['performance']['api_wait_coverage_complete']
    assert summary['provenance']['wait_event_evidence']['run0'].startswith('unverified')
    if field in ('elapsed_seconds', 'event_object'):
        assert summary['performance']['discovery_observed_span_seconds'] is None
        assert summary['provenance']['run_ids_with_invalid_discovery_logs'] == ['run0']


def test_cached_auto_selection_rejects_new_candidate(four, tmp_path):
    audit = check(four)
    root = Path(four[0]['runtime'])
    shutil.copytree(root/'exports/final', root/'exports/another')
    with pytest.raises(ValueError, match='Candidate inventory changed'):
        rp.publish(four, tmp_path/'out', expected_total=10, frozen_confirmed=True,
                   code_root=Path(__file__).parents[1], preflight_audit=audit)
    assert not (tmp_path/'out').exists()


def test_explicit_cached_selection_ignores_unselected_candidate(four, tmp_path, monkeypatch):
    for spec in four:
        spec['export'] = 'final'
    audit = check(four)
    root = Path(four[0]['runtime'])
    (root/'exports/another').mkdir()
    (root/'exports/another/manifest.json').write_text('broken')
    def no_inventory(*args): raise AssertionError('Override must not scan candidate inventory')
    monkeypatch.setattr(rp, '_candidate_inventory', no_inventory)
    snapshot = rp.publish(four, tmp_path/'out', expected_total=10, frozen_confirmed=True,
                          code_root=Path(__file__).parents[1], preflight_audit=audit)
    assert rp.verify_snapshot(snapshot)['complete']


def test_auto_selection_inventory_changed_during_aggregation(four, tmp_path, monkeypatch):
    audit = check(four)
    original = rp.prepare_combined_report
    def add_candidate(*args, **kwargs):
        result = original(*args, **kwargs)
        (Path(four[0]['runtime'])/'exports/new').mkdir()
        return result
    monkeypatch.setattr(rp, 'prepare_combined_report', add_candidate)
    with pytest.raises(ValueError, match='Candidate inventory changed'):
        rp.publish(four, tmp_path/'out', expected_total=10, frozen_confirmed=True,
                   code_root=Path(__file__).parents[1], preflight_audit=audit)
    assert not list((tmp_path/'out').rglob('complete.json'))


def test_candidate_added_during_output_copy_prevents_completion(four, tmp_path, monkeypatch):
    original = rp.shutil.copytree
    def copy_then_add(*args, **kwargs):
        result = original(*args, **kwargs)
        (Path(four[0]['runtime'])/'exports/new').mkdir(exist_ok=True)
        return result
    monkeypatch.setattr(rp.shutil, 'copytree', copy_then_add)
    with pytest.raises(ValueError, match='Candidate inventory changed'):
        rp.publish(four, tmp_path/'out', expected_total=10, frozen_confirmed=True,
                   code_root=Path(__file__).parents[1])
    assert not list((tmp_path/'out').rglob('complete.json'))


def test_preflight_records_checksum_timings_and_phase_logs(four):
    messages = []
    audit = rp.preflight(four, expected_total=10, frozen_confirmed=True, progress=messages.append)
    assert audit['ready']
    for row in audit['ranges']:
        chosen = next(c for c in row['candidates'] if c['export'] == row['selected'])
        assert chosen['validation_io']['elapsed_seconds'] >= 0
        assert chosen['validation_io']['checksum_bytes'] > 0
        assert chosen['validation_io']['checksum_files'] == len(chosen['manifest']['checksums'])
    assert any('checksum' in message for message in messages)
    assert any('decode' in message for message in messages)
