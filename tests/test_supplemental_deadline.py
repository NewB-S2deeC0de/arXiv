"""Synthetic helper tests; never execute the production crawler/parser/corpus."""
import argparse
import csv
import json
import os
from pathlib import Path
import sys
import time
import pytest
from supplemental_report.common import ReportError,sha
from supplemental_report.preflight import preflight,scan_storage
from supplemental_report.publish import publish
from supplemental_report.synthetic import make_fixture
from supplemental_deadline.projection import prepare,FIELDS
from supplemental_deadline.benchmark import choose,copy_versions,monitor,run


def test_projection_separate_minimal_readonly(tmp_path):
    specs,hand,pins=make_fixture(tmp_path);result=preflight(specs,hand,production=False,frozen_confirmed=True,pin_path=pins)
    for s in specs:result=scan_storage(result,s.key,scratch_parent=tmp_path,progress=lambda _:None)
    snap=publish(result,tmp_path/'snapshot',config_hash=result['provenance']['config_hash'])
    originals={str(p):(sha(p),p.stat().st_mtime_ns) for p in snap.rglob('*') if p.is_file()}
    out=prepare(snap,tmp_path/'projection',expected_marker_sha256=sha(snap/'complete.json'),production=False)
    with (out/'publications.csv').open() as f:
        reader=csv.DictReader(f);rows=list(reader);assert reader.fieldnames==list(FIELDS)
    assert len(rows)==8 and len({r['arxiv_id'] for r in rows})==8
    manifest=json.loads((out/'review_manifest.json').read_text())
    assert manifest['status']=='prepared_for_review_not_released' and len(manifest['source_public_sha256'])==14
    assert originals=={p:(sha(p),Path(p).stat().st_mtime_ns) for p in originals}
    with pytest.raises(ReportError,match='receipt'):prepare(snap,tmp_path/'bad',expected_marker_sha256='0'*64,production=False)
    with pytest.raises(ReportError):prepare(snap,snap/'nested',expected_marker_sha256=sha(snap/'complete.json'),production=False)


def test_cohort_deterministic_balanced_varied():
    rows={k:{f'2501.{i:05d}':{'versions_total':i%4} for i in range(12)} for k in ('a','b','c','d')}
    sample=choose(rows,5,63);assert sample==choose(rows,5,63) and len(sample)==20
    assert all(sum(r['range_key']==k for r in sample)==5 for k in rows)
    assert {min(r['observed_versions'],3) for r in sample}=={1,2,3} and sample!=choose(rows,5,64)
    with pytest.raises(ReportError):choose(rows,11)


def test_copy_bounds_hashes_and_readonly(tmp_path):
    source=tmp_path/'versions';source.mkdir();(source/'paper.tex').write_text('synthetic')
    original=(sha(source/'paper.tex'),(source/'paper.tex').stat().st_mtime_ns)
    size,records=copy_versions(source,tmp_path/'copy',deadline=time.monotonic()+5,max_bytes=100)
    assert size==9 and records[0]['sha256']==original[0]
    assert original==(sha(source/'paper.tex'),(source/'paper.tex').stat().st_mtime_ns)
    with pytest.raises(ReportError,match='size_budget'):copy_versions(source,tmp_path/'small',deadline=time.monotonic()+5,max_bytes=1)
    (source/'link').symlink_to(source/'paper.tex')
    with pytest.raises(ReportError,match='nonregular'):copy_versions(source,tmp_path/'linked',deadline=time.monotonic()+5,max_bytes=100)


def test_timeout_kills_child_tree(tmp_path):
    cmd=[sys.executable,'-c',"import subprocess,sys,time,pathlib; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);pathlib.Path('child.pid').write_text(str(p.pid));time.sleep(60)"]
    r=monitor(cmd,cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=.8,max_bytes=1000000,cadence=.05)
    assert r['status']=='incomplete' and r['stop_reason']=='wall_budget' and r['wall_seconds']<4
    assert r['rss_sampled_peak_bytes']>0 and r['rss_time_weighted_mean_bytes']>0
    import psutil
    pid=int((tmp_path/'child.pid').read_text());assert not psutil.pid_exists(pid) or psutil.Process(pid).status()==psutil.STATUS_ZOMBIE


def test_disk_budget(tmp_path):
    cmd=[sys.executable,'-c',"from pathlib import Path;import time;Path('large').write_bytes(b'x'*20000);time.sleep(60)"]
    r=monitor(cmd,cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=3,max_bytes=10000,cadence=.05)
    assert r['status']=='incomplete' and r['stop_reason']=='disk_budget'


def test_default_and_expired_deadline_do_not_execute():
    args=argparse.Namespace(execute=False,frozen_confirmed=False,baseline_verified=False,report_ready=False)
    with pytest.raises(ReportError,match='gates'):run(args)
    args=argparse.Namespace(execute=True,frozen_confirmed=True,baseline_verified=True,report_ready=True,deadline='2020-01-01T00:00:00+07:00',max_seconds=600)
    with pytest.raises(ReportError,match='deadline'):run(args)


def test_cpu_notebook_pins_clean_helpers_and_defaults_off():
    import ast
    import nbformat
    import subprocess
    root=Path(__file__).resolve().parents[1]
    book=nbformat.read(root/'notebooks/benchmark_supplemental_cpu.ipynb',as_version=4);nbformat.validate(book)
    code='\n'.join(c.source for c in book.cells if c.cell_type=='code');ast.parse(code)
    for flag in ('RUN_SETUP','RUN_BENCHMARK','FROZEN_CONFIRMED','BASELINE_VERIFIED','REPORT_READY'):assert f'{flag} = False' in code
    assignments={node.targets[0].id:ast.literal_eval(node.value) for node in ast.parse(code).body if isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name) and isinstance(node.value,ast.Constant)}
    revision=assignments['HELPER_REVISION'];assert len(revision)==40
    for name in ('benchmark.py','projection.py'):
        pinned=subprocess.check_output(['git','show',revision+':src/supplemental_deadline/'+name],cwd=root)
        assert pinned==(root/'src/supplemental_deadline'/name).read_bytes()
    assert assignments['PARSER_REVISION']=='1f1ee64f3b7f349075b0221e109791749f60971e'
    assert all(not c.get('outputs') and c.get('execution_count') is None for c in book.cells if c.cell_type=='code')


def test_original_producer_checkout_protected(tmp_path):
    from supplemental_deadline.projection import producer_roots
    from supplemental_report.common import outside_inputs
    code=tmp_path/'original-producer';pins=code/'config/supplemental-metrics-pins.json'
    roots=producer_roots({'config':{'pin_path':str(pins)}})
    with pytest.raises(ReportError,match='overlaps'):outside_inputs(code/'new-output',roots)
    assert outside_inputs(tmp_path/'new-review',roots)==tmp_path/'new-review'


def test_frozen_runtime_binding_unchanged():
    import subprocess
    from supplemental_report.common import code_binding
    root=Path(__file__).resolve().parents[1]
    for name,h in code_binding().items():
        frozen=subprocess.check_output(['git','show','fe3499b97d0f90611201c613007af2e00a699fa6:'+name],cwd=root)
        import hashlib
        assert hashlib.sha256(frozen).hexdigest()==h,name
