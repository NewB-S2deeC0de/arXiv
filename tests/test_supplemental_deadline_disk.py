"""Deterministic live-output races, using only disposable synthetic files/children."""
import argparse
import csv
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import sys
import pytest
from supplemental_report.common import ReportError,sha
import supplemental_deadline.benchmark as bench


def rename_after_listing(monkeypatch,root,*,directory=False):
    original=bench.os.walk
    def walk(path,**kwargs):
        for current,dirs,names in original(path,**kwargs):
            if Path(current)==root:
                if directory:(root/'shard.tmp').rmdir()
                else:(root/'checkpoint.json.tmp').replace(root/'checkpoint.json')
            yield current,dirs,names
    monkeypatch.setattr(bench.os,'walk',walk)


def test_atomic_temp_rename_is_unstable_not_zero(tmp_path,monkeypatch):
    (tmp_path/'checkpoint.json.tmp').write_bytes(b'checkpoint')
    rename_after_listing(monkeypatch,tmp_path)
    sample=bench.live_disk_sample(tmp_path)
    assert sample['state']=='unstable' and sample['logical_bytes'] is None
    assert sample['disappeared_entries']>=1


def test_final_stat_still_rejects_atomic_rename_race(tmp_path,monkeypatch):
    (tmp_path/'checkpoint.json.tmp').write_bytes(b'checkpoint')
    rename_after_listing(monkeypatch,tmp_path)
    with pytest.raises(FileNotFoundError):bench.logical_bytes(tmp_path)


def test_disappeared_directory_invalidates_live_sample(tmp_path,monkeypatch):
    (tmp_path/'shard.tmp').mkdir();rename_after_listing(monkeypatch,tmp_path,directory=True)
    sample=bench.live_disk_sample(tmp_path)
    assert sample['state']=='unstable' and sample['logical_bytes'] is None
    assert sample['disappeared_entries']>=1


@pytest.mark.parametrize('live',[False,True])
def test_walk_permission_errors_are_not_silently_omitted(tmp_path,monkeypatch,live):
    def denied(path,*,onerror,**kwargs):
        onerror(PermissionError(13,'synthetic denied directory'))
        yield  # os.walk must be a generator.
    monkeypatch.setattr(bench.os,'walk',denied)
    with pytest.raises(PermissionError):bench.disk_inventory(tmp_path,live=live)


@pytest.mark.parametrize('kind',['symlink','fifo','file_budget'])
def test_live_sampler_keeps_safety_checks(tmp_path,kind):
    if kind=='symlink':(tmp_path/'entry').symlink_to(tmp_path/'target')
    elif kind=='fifo':os.mkfifo(tmp_path/'entry')
    else:(tmp_path/'entry').write_bytes(b'x')
    with pytest.raises(ReportError):bench.live_disk_sample(tmp_path,max_files=0 if kind=='file_budget' else 10)


def test_monitor_retries_only_on_scheduled_tick_and_marks_partial(tmp_path,monkeypatch):
    calls=0
    def observe(root):
        nonlocal calls
        calls+=1
        return {'state':'unstable' if calls==1 else 'stable','logical_bytes':None if calls==1 else 7,'disappeared_entries':int(calls==1)}
    monkeypatch.setattr(bench,'live_disk_sample',observe)
    result=bench.monitor([sys.executable,'-c','import time;time.sleep(.25)'],cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=3,max_bytes=1000,cadence=.05)
    assert result['status']=='incomplete' and result['returncode']==0 and result['stop_reason'] is None
    assert result['disk_sampling_state']=='partial' and result['unstable_disk_samples']==1
    assert result['samples'][0]['scratch_bytes'] is None
    assert result['samples'][0]['disk_diagnostic']=='concurrent_disappearance'
    assert result['scratch_sampled_peak_bytes']==7 and result['output_sampled_peak_bytes'] is None


def test_persistent_instability_stops_child_with_bounded_samples(tmp_path,monkeypatch):
    monkeypatch.setattr(bench,'live_disk_sample',lambda root:{'state':'unstable','logical_bytes':None,'disappeared_entries':1})
    result=bench.monitor([sys.executable,'-c','import time;time.sleep(60)'],cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=3,max_bytes=1000,cadence=.05)
    assert result['status']=='incomplete' and result['stop_reason']=='disk_sampling_unstable'
    assert len(result['samples'])==3 and result['returncode']!=0
    assert result['scratch_sampled_peak_bytes'] is None


@pytest.mark.parametrize('error,reason',[(PermissionError(13,'private path omitted'),'permission_error'),(OSError(5,'synthetic IO'),'io_error'),(ReportError('benchmark_nested_link'),'safety_error')])
def test_fatal_sampler_error_retains_sample_and_kills_child(tmp_path,monkeypatch,error,reason):
    def fail(root):raise error
    monkeypatch.setattr(bench,'live_disk_sample',fail)
    result=bench.monitor([sys.executable,'-c','import time;time.sleep(60)'],cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=3,max_bytes=1000,cadence=.05)
    assert result['status']=='incomplete' and result['stop_reason']=='disk_sampling_'+reason
    assert len(result['samples'])==1 and result['returncode']!=0
    assert result['samples'][0]['scratch_bytes'] is None
    assert result['samples'][0]['disk_diagnostic']==reason
    assert 'private path' not in json.dumps(result)


@pytest.fixture
def run_args(tmp_path,monkeypatch):
    # Stub unrelated snapshot gates; never execute a parser or use real inputs.
    snapshot=tmp_path/'snapshot';snapshot.mkdir();(snapshot/'complete.json').write_text('{}')
    (snapshot/'provenance.json').write_text('{}')
    frozen=tmp_path/'frozen';frozen.mkdir()
    audit={'config':{'pin_path':str(tmp_path/'pins.json'),'handoffs':{}},'rows':{},
           'resolved_specs':[{'key':'test','canonical':str(frozen),'recovery':None,'export':str(frozen)}]}
    (snapshot/'audit.json').write_text(json.dumps(audit))
    parser=tmp_path/'parser';parser.mkdir()
    monkeypatch.setattr(bench,'reviewed_parser',lambda repo:None)
    monkeypatch.setattr(bench,'reviewed_provenance',lambda p:None)
    monkeypatch.setattr(bench,'verify_snapshot',lambda p:None)
    monkeypatch.setattr(bench,'choose',lambda *args:[{'range_key':'test','arxiv_id':'2501.00001','observed_versions':1}])
    monkeypatch.setattr(bench.subprocess,'check_output',lambda args,**kwargs:'' if args[-1]=='--porcelain' else '0'*40)
    args=argparse.Namespace(execute=True,frozen_confirmed=True,baseline_verified=True,report_ready=True,
          deadline=(datetime.now(timezone.utc)+timedelta(hours=4)).isoformat(),max_seconds=3,max_bytes=100000,
          parser_repo=parser,snapshot=snapshot,expected_marker_sha256=sha(snapshot/'complete.json'),out=tmp_path/'review',per_range=1,seed=63)
    return args


def test_run_writes_review_receipts_after_sampler_permission_failure(run_args,monkeypatch):
    original=bench.monitor
    monkeypatch.setattr(bench,'monitor',lambda command,**kwargs:original([sys.executable,'-c','import time;time.sleep(60)'],**kwargs))
    def denied(root):raise PermissionError(13,'synthetic')
    monkeypatch.setattr(bench,'live_disk_sample',denied)
    out=bench.run(run_args);review=json.loads((out/'benchmark_review.json').read_text())
    assert review['benchmark_complete'] is False
    assert review['measurement']['stop_reason']=='disk_sampling_permission_error'
    assert review['final_output_logical_bytes'] is None
    with (out/'resource_samples.csv').open() as stream:rows=list(csv.DictReader(stream))
    assert len(rows)==1 and rows[0]['scratch_bytes']=='' and rows[0]['disk_diagnostic']=='permission_error'


def test_monitor_survives_actual_atomic_rename_between_listing_and_stat(tmp_path,monkeypatch):
    output=tmp_path/'output';output.mkdir();(output/'checkpoint.json.tmp').write_bytes(b'checkpoint')
    original=bench.os.walk;renamed=False
    def walk(path,**kwargs):
        nonlocal renamed
        for current,dirs,names in original(path,**kwargs):
            if Path(current)==output and not renamed:
                (output/'checkpoint.json.tmp').replace(output/'checkpoint.json');renamed=True
            yield current,dirs,names
    monkeypatch.setattr(bench.os,'walk',walk)
    result=bench.monitor([sys.executable,'-c','import time;time.sleep(.25)'],cwd=tmp_path,env=dict(os.environ),work=tmp_path,seconds=3,max_bytes=1000,cadence=.05)
    assert renamed and result['returncode']==0 and result['stop_reason'] is None
    assert result['disk_sampling_state']=='partial' and result['status']=='incomplete'
    assert result['samples'][0]['output_bytes'] is None
    assert result['output_sampled_peak_bytes']==len(b'checkpoint')
    assert bench.logical_bytes(output)==len(b'checkpoint')



def test_final_output_safety_failure_keeps_review_incomplete(run_args,monkeypatch):
    from m2_report.common import COUNTERS
    def completed(command,*,work,**kwargs):
        output=work/'output';output.mkdir()
        (output/'unsafe').symlink_to(work/'process.log')
        (output/'manifest.json').write_text('{}')
        (work/'staging.json').write_text(json.dumps({'seconds':.1,'input_bytes':1}))
        with (output/'coverage.csv').open('w',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=['arxiv_id',*COUNTERS,'seconds']);writer.writeheader()
            writer.writerow({'arxiv_id':'2501.00001',**{c:int(c in ('versions_total','versions_parsed')) for c in COUNTERS},'seconds':.1})
        return {'status':'completed','stop_reason':None,'disk_sampling_state':'complete','samples':[]}
    monkeypatch.setattr(bench,'monitor',completed)
    out=bench.run(run_args);review=json.loads((out/'benchmark_review.json').read_text())
    assert review['benchmark_complete'] is False and review['final_output_logical_bytes'] is None
    assert review['measurement']['stop_reason']=='final_output_validation_failed'
    assert (out/'resource_samples.csv').is_file()
