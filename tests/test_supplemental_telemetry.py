import json
from pathlib import Path
import shutil
import pytest
from supplemental_report.common import Inputs,ReportError,sha,write_json
from supplemental_report.m1_telemetry import resources,events,audit_sessions
from test_supplemental_fixtures import make_fixture,csv_file


def run_record(incomplete=False):return {'run_id':'r','incomplete':incomplete,'wall_seconds':10,'active_wall_seconds':99999,'started_at':'2026-12-01T00:00:00+00:00','finished_at':'2026-12-01T00:00:10+00:00'}

def event_file(tmp_path,rows):
    p=tmp_path/'events.jsonl';p.write_text(''.join(json.dumps({'run_id':'r',**row})+'\n' for row in rows));return p


def test_wait_exact_complete_gates(tmp_path):
    rows=[{'event':'waiting','elapsed_seconds':0,'service':'arxiv','wait_category':'rate_limit','job':['2501.00001',0,'discovery',0]},
          {'event':'wait_end','elapsed_seconds':5,'seconds':20,'service':'arxiv','wait_category':'rate_limit','job':['2501.00001',0,'discovery',0]}]
    p=event_file(tmp_path,rows);run=run_record()
    assert events(p,'r',run,Inputs())['api_wait_seconds'] is None
    run['wait_events_coverage']={'complete':True,'unit':'seconds','event_count':2,'sha256':sha(p)}
    result=events(p,'r',run,Inputs());assert result['api_wait_seconds']=={'arxiv_rate_limit':20}
    # Overlapping waits can exceed wall; never infer effective duration.
    run['incomplete']=True;assert events(p,'r',run,Inputs())['api_wait_seconds'] is None
    run['incomplete']=False
    for key,value in [('unit','ms'),('event_count',1),('sha256','0'*64),('complete',False)]:
        changed={**run,'wait_events_coverage':{**run['wait_events_coverage'],key:value}}
        assert events(p,'r',changed,Inputs())['api_wait_seconds'] is None


@pytest.mark.parametrize('rows',[
 [{'event':'wait_end','elapsed_seconds':1,'seconds':1,'service':'arxiv','wait_category':'pacing'}],
 [{'event':'waiting','elapsed_seconds':1,'service':'s2','wait_category':'unknown'}],
 [{'event':'waiting','elapsed_seconds':1,'service':'s2','wait_category':'pacing'}]])
def test_unpaired_unknown_waits(tmp_path,rows):
    p=event_file(tmp_path,rows);run=run_record();run['wait_events_coverage']={'complete':True,'unit':'seconds','event_count':len(rows),'sha256':sha(p)}
    assert events(p,'r',run,Inputs())['api_wait_seconds'] is None


def test_truncated_final_vs_interior(tmp_path):
    p=event_file(tmp_path,[{'event':'started','elapsed_seconds':1}]);p.write_bytes(p.read_bytes()+b'{"run_id":')
    result=events(p,'r',run_record(),Inputs());assert result['state']=='partial' and result['invalid_lines']==1
    p.write_bytes(p.read_bytes()+b'\n{}\n')
    with pytest.raises(ReportError,match='interior'):events(p,'r',run_record(),Inputs())


@pytest.mark.parametrize('values',[[0,0],[2,1],[0,-1],[0,float('nan')],[0,float('inf')]])
def test_bad_resource_intervals(tmp_path,values):
    p=tmp_path/'resources.csv';csv_file(p,['elapsed_seconds','utc','rss_bytes','disk_bytes'],[dict(elapsed_seconds=v,utc='2026-12-01T00:00:00+00:00',rss_bytes=100,disk_bytes=0) for v in values])
    with pytest.raises(ReportError):resources(p,run_record(),Inputs())


def test_one_sample_no_interpolation(tmp_path):
    p=tmp_path/'resources.csv';csv_file(p,['elapsed_seconds','utc','rss_bytes','disk_bytes'],[dict(elapsed_seconds=0,utc='2026-12-01T00:00:00+00:00',rss_bytes=123,disk_bytes=0)])
    result=resources(p,run_record(),Inputs());assert result['mean_rss_bytes'] is None and result['sampled_seconds']==0 and result['sampled_peak_bytes']==123


def test_seventeen_runs_duplicate_artifact_dedup_and_conflict(tmp_path):
    specs,_,_=make_fixture(tmp_path,run_counts=(17,8,7,13));s=specs[0]
    shutil.copytree(s.canonical/'metrics',s.recovery/'metrics');shutil.copytree(s.canonical/'logs',s.recovery/'logs')
    runs=json.loads((s.export/'run_metrics.json').read_text())
    pub,private=audit_sessions([s.canonical,s.recovery],runs,s.ids,Inputs(),{})
    assert pub['availability']['expected_runs']==17 and len(private)==17
    assert pub['observed_candidate_metrics']['resource_sample_count']==51
    assert pub['observed_candidate_metrics']['active_wall_seconds']==170
    assert pub['availability']['incomplete_wall']==1 # finished_at does not override incomplete=true.
    p=s.recovery/'metrics/run-0-0/resources.csv';p.write_text(p.read_text()+'\n')
    with pytest.raises(ReportError,match='conflicting'):audit_sessions([s.canonical,s.recovery],runs,s.ids,Inputs(),{})


def test_missing_and_candidate_receipts_not_promoted(tmp_path):
    specs,_,_=make_fixture(tmp_path);s=specs[0];runs=json.loads((s.export/'run_metrics.json').read_text())
    p=s.canonical/'metrics/run-0-0/summary.json';run=json.loads(p.read_text());run['incomplete']=False;write_json(p,run)
    pub,private=audit_sessions([s.canonical],runs,s.ids,Inputs(),{})
    assert pub['availability']['matching_frozen_receipt']==0
    assert pub['observed_candidate_metrics']['rss_time_weighted_mean_bytes'] is None
    assert pub['conclusion']=='no_new_complete_telemetry'
    p.unlink();shutil.rmtree(s.canonical/'metrics/run-0-0');shutil.rmtree(s.canonical/'logs/run-0-0')
    pub,private=audit_sessions([s.canonical],runs,s.ids,Inputs(),{})
    assert pub['availability']['observed_runs']==0 and pub['availability']['incomplete_wall']==1


@pytest.mark.parametrize('row',[{'event':'started','elapsed_seconds':True},{'event':'started','elapsed_seconds':-1},{'event':'started','elapsed_seconds':0,'run_id':'wrong'}])
def test_event_type_identity(tmp_path,row):
    p=event_file(tmp_path,[row])
    with pytest.raises(ReportError):events(p,'r',run_record(),Inputs())


def test_exact_artifact_union_and_duplicate_papers_rejected(tmp_path):
    specs,_,_=make_fixture(tmp_path);s=specs[0]
    runs=json.loads((s.export/'run_metrics.json').read_text())
    dest=s.recovery/'metrics/run-0-0';dest.mkdir(parents=True)
    # Artifact union: receipt remains canonical, resources only in recovery.
    shutil.move(s.canonical/'metrics/run-0-0/resources.csv',dest/'resources.csv')
    pub,_=audit_sessions([s.canonical,s.recovery],runs,s.ids,Inputs(),{})
    assert pub['observed_candidate_metrics']['resource_sample_count']==3
    papers=s.canonical/'metrics/run-0-0/paper_metrics.csv';lines=papers.read_text().splitlines();papers.write_text('\n'.join(lines+[lines[1]])+'\n')
    with pytest.raises(ReportError,match='paper_timing_identity'):audit_sessions([s.canonical,s.recovery],runs,s.ids,Inputs(),{})


def test_delayed_checkpoint_capture_keeps_monotonic_weighted_mean(tmp_path):
    p=tmp_path/'resources.csv'
    csv_file(p,['elapsed_seconds','utc','rss_bytes','disk_bytes'],[
        dict(elapsed_seconds=t,utc=utc,rss_bytes=rss,disk_bytes=0)
        for t,utc,rss in [(0,'2026-12-01T00:00:03+00:00',100),(2,'2026-12-01T00:00:06+00:00',200),(10,'2026-12-01T00:00:15+00:00',400)]])
    result=resources(p,run_record(),Inputs())
    assert result['mean_rss_bytes']==180 and result['sampled_seconds']==10
    assert result['clock_quality']['max_absolute_utc_elapsed_difference_seconds']==5


def test_utc_adjustments_are_diagnostics_not_monotonic_failures(tmp_path):
    p=tmp_path/'resources.csv'
    csv_file(p,['elapsed_seconds','utc','rss_bytes','disk_bytes'],[
        dict(elapsed_seconds=t,utc=utc,rss_bytes=100,disk_bytes=0)
        for t,utc in [(0,'2026-12-01T00:00:04+00:00'),(1,'2026-11-30T23:59:59+00:00'),(2,'2026-12-01T00:01:02+00:00')]])
    result=resources(p,run_record(),Inputs())
    assert result['mean_rss_bytes']==100 and result['clock_quality']['utc_backwards_steps']==1
    log=event_file(tmp_path,[{'event':'started','elapsed_seconds':0,'utc':'2026-12-01T00:00:04+00:00'},
                             {'event':'finished','elapsed_seconds':2,'utc':'2026-11-30T23:59:59+00:00'}])
    assert events(log,'r',run_record(),Inputs())['clock_quality']['utc_backwards_steps']==1


def test_four_range_preflight_accepts_delayed_resource_capture(tmp_path):
    from supplemental_report.preflight import preflight
    specs,hand,pins=make_fixture(tmp_path);p=specs[0].canonical/'metrics/run-0-0/resources.csv'
    text=p.read_text().replace('00:00:00+00:00','00:00:03+00:00').replace('00:00:02+00:00','00:00:06+00:00').replace('00:00:10+00:00','00:00:15+00:00');p.write_text(text)
    result=preflight(specs,hand,production=False,pin_path=pins,frozen_confirmed=True)
    assert result['m1_telemetry']['candidate_group']['rss_time_weighted_mean_bytes']==180
    assert result['per_range']['range-0']['m1_telemetry']['clock_quality']['resources']['max_absolute_utc_elapsed_difference_seconds']==5
    assert result['m1_telemetry']['conclusion']=='no_new_complete_telemetry'
