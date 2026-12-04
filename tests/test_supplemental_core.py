import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import pytest
from supplemental_report.common import ReportError, Inputs, digest, load_pins, sha, write_json
from supplemental_report.preflight import preflight, scan_storage, inventory, production_specs, resolve_specs, sealed,validate_result
from supplemental_report.publish import publish,handoff,verify_snapshot,public_paths
from test_supplemental_fixtures import make_fixture

@pytest.fixture
def bundle(tmp_path):return make_fixture(tmp_path)

def run(bundle,**kw):
    specs,hand,pins=bundle
    return preflight(specs,hand,production=False,frozen_confirmed=True,pin_path=pins,**kw)

def scanned(bundle,tmp_path):
    result=run(bundle)
    for s in bundle[0]:result=scan_storage(result,s.key,scratch_parent=tmp_path,progress=lambda x:None)
    return result


def test_full_roundtrip_no_input_mutation(bundle,tmp_path):
    originals={str(p):(sha(p),p.stat().st_mtime_ns) for p in tmp_path.rglob('*') if p.is_file()}
    result=scanned(bundle,tmp_path)
    assert result['summary']['production'] is False
    assert result['storage']['covered_ranges']==4 and result['storage']['state']=='complete'
    assert result['m2_coverage']['processed']==8
    assert result['m2_coverage']['categories']=={'full':0,'partial':4,'none':4,'zero_denominator':0}
    assert result['m1_telemetry']['availability']['incomplete_wall']==4
    assert result['m1_telemetry']['api_wait_seconds'] is None
    assert result['per_range']['range-0']['m1_telemetry']['observed_candidate_metrics']['rss_time_weighted_mean_bytes']==180
    snap=publish(result,tmp_path/'snapshot',config_hash=result['provenance']['config_hash']);verify_snapshot(snap)
    public=handoff(snap,tmp_path/'handoff')
    assert len(list(p for p in public.rglob('*') if p.is_file()))==14
    assert not (public/'audit.json').exists() and not (public/'publications.csv').exists()
    assert '2501.00001' in (snap/'publications.csv').read_text()
    assert all('2501.00001' not in p.read_text() for p in public.rglob('*') if p.is_file())
    assert originals=={name:(sha(name),Path(name).stat().st_mtime_ns) for name in originals}


def test_inventory_no_payload_reads(bundle,monkeypatch):
    original=Path.open
    def guard(self,*args,**kw):
        if 'parsed' in self.parts or 'data' in self.parts:pytest.fail('payload read')
        return original(self,*args,**kw)
    monkeypatch.setattr(Path,'open',guard)
    assert len(inventory(bundle[0]))==4


@pytest.mark.parametrize('kind',['coverage','handoff','manifest','run_metrics'])
def test_wrong_hash_blocks(bundle,kind):
    specs,hand,_=bundle
    path=specs[0].canonical/'parsed/coverage.csv' if kind=='coverage' else hand['m1']/'summary.json' if kind=='handoff' else specs[0].export/('manifest.json' if kind=='manifest' else 'run_metrics.json')
    path.write_text(path.read_text()+' ')
    with pytest.raises(ReportError,match='checksum'):run(bundle)


def test_writer_marker(bundle):
    root=bundle[0][0].canonical;(root/'progress').mkdir();(root/'progress/active_run.json').write_text('{}')
    with pytest.raises(ReportError,match='active_writer'):run(bundle)


def test_freeze_and_production_gates(bundle):
    specs,hand,pins=bundle
    with pytest.raises(ReportError,match='freeze'):preflight(specs,hand,production=False,pin_path=pins)
    with pytest.raises(ReportError,match='production_pins'):preflight(specs,hand,production=True,pin_path=pins,frozen_confirmed=True)
    assert [len(s.ids) for s in production_specs('/not-accessed')]==[5000]*4


def test_no_pipeline_imports():
    code="import sys;import supplemental_report.preflight,supplemental_report.publish;assert not any(k.split('.')[0] in ('crawler','parser','matching','standardization') for k in sys.modules)"
    subprocess.run([sys.executable,'-c',code],check=True)


@pytest.mark.parametrize('mode',['edited','changed_input','stale_config'])
def test_stale_result(bundle,tmp_path,mode):
    result=scanned(bundle,tmp_path)
    if mode=='edited':result['summary']['assigned_papers']=1
    elif mode=='changed_input':(bundle[0][0].canonical/'parsed/coverage.csv').write_text('changed')
    config='wrong' if mode=='stale_config' else result['provenance']['config_hash']
    with pytest.raises(ReportError):publish(result,tmp_path/'snapshot',config_hash=config)
    assert not (tmp_path/'snapshot').exists()


def test_output_overlap_and_existing(bundle,tmp_path):
    result=scanned(bundle,tmp_path);config=result['provenance']['config_hash']
    with pytest.raises(ReportError):publish(result,bundle[0][0].canonical/'output',config_hash=config)
    existing=tmp_path/'existing';existing.mkdir();(existing/'keep').write_text('keep')
    with pytest.raises(ReportError):publish(result,existing,config_hash=config)
    assert (existing/'keep').read_text()=='keep'


def test_fuse_fallback_and_final_corruption(bundle,tmp_path,monkeypatch):
    import supplemental_report.publish as module
    result=scanned(bundle,tmp_path)
    def fail(*args):raise OSError('rename unsupported')
    monkeypatch.setattr(Path,'rename',fail)
    snap=publish(result,tmp_path/'snapshot',config_hash=result['provenance']['config_hash'])
    handoff(snap,tmp_path/'public')
    original=module.atomic_new
    def corrupt(staged,dest):original(staged,dest);(dest/'summary.json').write_text('{}')
    monkeypatch.setattr(module,'atomic_new',corrupt)
    with pytest.raises(ReportError):publish(result,tmp_path/'broken',config_hash=result['provenance']['config_hash'])
    assert not (tmp_path/'broken').exists()
    with pytest.raises(ReportError):handoff(snap,tmp_path/'broken-handoff')
    assert not (tmp_path/'broken-handoff').exists()


@pytest.mark.parametrize('value',[2024.12345,1234.5678,2501.00001])
def test_numeric_privacy_roundtrip(bundle,tmp_path,value):
    result=scanned(bundle,tmp_path);result['provenance']['aggregator_seconds']=value;sealed(result)
    snap=publish(result,tmp_path/'snap',config_hash=result['provenance']['config_hash']);handoff(snap,tmp_path/'public')
    assert json.loads((tmp_path/'public/provenance.json').read_text())['aggregator_seconds']==value


@pytest.mark.parametrize('value',['2501.00001v2','/tmp/private','user@example.org','ghp_'+'x'*30])
def test_private_strings_block(bundle,tmp_path,value):
    result=scanned(bundle,tmp_path);result['summary']['unsafe']=value;sealed(result)
    with pytest.raises(ReportError):publish(result,tmp_path/'snap',config_hash=result['provenance']['config_hash'])


def test_extra_files_size_and_no_overwrite(bundle,tmp_path):
    result=scanned(bundle,tmp_path);snap=publish(result,tmp_path/'snap',config_hash=result['provenance']['config_hash'])
    with pytest.raises(ReportError):handoff(snap,tmp_path/'public',max_bytes=1)
    public=handoff(snap,tmp_path/'public')
    with pytest.raises(ReportError):handoff(snap,public)
    (snap/'extra').write_text('x')
    with pytest.raises(ReportError):verify_snapshot(snap)


def test_oracle_constants():
    pins=load_pins();assert len(pins['handoffs']['m1'])==len(pins['handoffs']['m2'])==12
    assert sum(len(p['run_ids']) for p in pins['ranges'].values())==45
    assert pins['ranges']['2024-10_23025_to_2024-11_03798']['export_manifest_sha256']=='d10880b64f72dce82705876eb566eb052a4a11fabfa765bf912b9ceb7ac25fb1'
    assert pins['baseline']['m1']['mean_active_seconds_per_assigned_paper'] is None


def test_root_alias_nested_and_bad_export(bundle):
    from dataclasses import replace
    from supplemental_report.common import strict_load
    specs,_,path=bundle;pins=strict_load(path)
    for changed in [replace(specs[1],canonical=specs[0].canonical),replace(specs[0],recovery=specs[0].canonical),replace(specs[0],export=specs[0].export.parent/'wrong')]:
        other=list(specs);other[0 if changed.key=='range-0' else 1]=changed
        with pytest.raises((ReportError,FileNotFoundError)):resolve_specs(other,pins,False)


def test_stale_module_binding(bundle,monkeypatch):
    result=run(bundle)
    monkeypatch.setattr('supplemental_report.preflight.code_binding',lambda:{})
    with pytest.raises(ReportError,match='code_changed'):validate_result(result)


def test_nested_handoff_symlink_and_extra(bundle,tmp_path):
    _,hand,_=bundle
    p=hand['m1']/'per_range/range-0/summary.json';p.unlink();p.symlink_to(tmp_path/'unknown')
    with pytest.raises(ReportError,match='symlink'):run(bundle)


def test_partial_publish_requires_explicit_scope(bundle,tmp_path):
    result=run(bundle);result=scan_storage(result,'range-0',scratch_parent=tmp_path,progress=lambda _:None)
    with pytest.raises(ReportError,match='storage_review'):publish(result,tmp_path/'snap',config_hash=result['provenance']['config_hash'])
    snap=publish(result,tmp_path/'partial',config_hash=result['provenance']['config_hash'],allow_partial=True)
    assert json.loads((snap/'storage.json').read_text())['complete_logical_bytes'] is None


def test_input_row_line_and_total_budgets(tmp_path):
    p=tmp_path/'large';p.write_text('x'*20)
    with pytest.raises(ReportError,match='byte_budget'):Inputs(max_bytes=10).track(p)
    from test_supplemental_fixtures import csv_file
    p=tmp_path/'csv';csv_file(p,['x'],[{'x':'y'*10}])
    with pytest.raises(ReportError,match='line_budget'):list(Inputs(line_bytes=5).csv(p,['x']))


def test_optional_manifest_rehash_is_explicit(bundle):
    # Synthetic manifest bytes deliberately differ from inherited frozen expectation.
    run(bundle)
    with pytest.raises(ReportError,match='checksum'):run(bundle,rehash_m2_manifests=True)


def test_root_shortcut_resolves_only_at_allowlisted_top(bundle,tmp_path):
    from dataclasses import replace
    from supplemental_report.common import strict_load
    specs,_,pins=bundle;alias=tmp_path/'shortcut';alias.symlink_to(specs[1].canonical,target_is_directory=True)
    other=list(specs);other[1]=replace(specs[1],canonical=alias,export=alias/'exports'/specs[1].export.name)
    resolved=resolve_specs(other,strict_load(pins),False)
    assert resolved[1].canonical==specs[1].canonical


def test_selected_export_subtotal_nonadditive_and_recovery_separate(bundle,tmp_path):
    result=scanned(bundle,tmp_path)
    scan=result['storage']['per_range']['range-0']
    assert scan['selected_export_nonadditive']['complete_logical_bytes']>0
    assert 'recovery_corpus' in scan['recovery']['categories']
    assert not any(k.startswith('recovery') for k in result['storage']['current_categories'])
    assert result['storage']['complete_logical_bytes']==sum(p['canonical']['complete_logical_bytes'] for p in result['storage']['per_range'].values())


def test_completion_written_last_and_copy_failure_ownership(bundle,tmp_path,monkeypatch):
    import supplemental_report.publish as module
    result=scanned(bundle,tmp_path);original=module.write_json;observed=[]
    def write(path,obj):
        if Path(path).name=='complete.json':
            observed.append(True)
            for name,h in obj['checksums'].items():assert sha(Path(path).parent/name)==h
        return original(path,obj)
    monkeypatch.setattr(module,'write_json',write)
    snap=publish(result,tmp_path/'snapshot',config_hash=result['provenance']['config_hash'])
    assert observed==[True]
    def reject(*a):raise OSError('FUSE rename')
    monkeypatch.setattr(Path,'rename',reject)
    copy=shutil.copyfile
    def fail(source,target,*a,**k):
        if Path(target).is_relative_to(tmp_path/'failed'):raise OSError('copy failed')
        return copy(source,target,*a,**k)
    monkeypatch.setattr(shutil,'copyfile',fail)
    with pytest.raises(OSError):handoff(snap,tmp_path/'failed')
    assert not (tmp_path/'failed').exists()

@pytest.mark.parametrize('value',[{'token':'private'},{'citation_key':'smith2020'},{'value':'hep-th/9901001v2'}])
def test_additional_string_privacy(value):
    from supplemental_report.publish import supplemental_privacy
    with pytest.raises(ReportError):supplemental_privacy(value)
