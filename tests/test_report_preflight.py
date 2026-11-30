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
