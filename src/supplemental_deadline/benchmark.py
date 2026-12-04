"""Opt-in bounded CPU cohort experiment; private artifacts, no automatic release."""
import argparse
from collections import Counter
import csv
from datetime import datetime,timezone
import hashlib
import importlib.metadata
import os
from pathlib import Path
import platform
import signal
import stat
import subprocess
import sys
import time
import psutil
from supplemental_report.common import need,safe_path,sha,strict_load,write_json,outside_inputs
from supplemental_report.publish import verify_snapshot,check_destination
from .projection import reviewed_provenance,producer_roots

PARSER_COMMIT='1f1ee64f3b7f349075b0221e109791749f60971e'


def choose(rows,per_range=5,seed=63):
    """Hash rank within version-count strata 1/2/3+; exclude zero-version rows, then round robin per range."""
    need(type(per_range) is int and 1<=per_range<=10,'cohort_limit');selected=[]
    for key,papers in sorted(rows.items()):
        groups={1:[],2:[],3:[]}
        for paper,row in papers.items():
            n=row['versions_total'];need(type(n) is int and n>=0,'invalid_versions')
            if n:groups[min(n,3)].append(paper)
        for group in groups.values():group.sort(key=lambda p:hashlib.sha256(f'{seed}:{key}:{p}'.encode()).hexdigest())
        chosen=[]
        while len(chosen)<per_range:
            progress=False
            for group in groups.values():
                if group and len(chosen)<per_range:chosen.append(group.pop(0));progress=True
            if not progress:break
        need(len(chosen)==per_range,'insufficient_cohort')
        selected += [{'range_key':key,'arxiv_id':p,'observed_versions':papers[p]['versions_total']} for p in chosen]
    return selected


def disk_inventory(root,max_files=100000,*,live=False):
    """A vanished live entry invalidates this sample, never contributes zero."""
    total=files=disappeared=0
    def missing(exc):
        nonlocal disappeared
        if live and isinstance(exc,FileNotFoundError):disappeared+=1
        else:raise exc
    try:
        mode=Path(root).lstat().st_mode
        need(stat.S_ISDIR(mode) and not stat.S_ISLNK(mode),'benchmark_disk_root_type')
    except FileNotFoundError as exc:
        missing(exc)
    for directory,dirs,names in os.walk(root,followlinks=False,onerror=missing):
        for name in [*dirs,*names]:
            try:s=(Path(directory)/name).lstat()
            except FileNotFoundError as exc:
                missing(exc);continue
            need(not stat.S_ISLNK(s.st_mode),'benchmark_nested_link')
            if stat.S_ISREG(s.st_mode):total+=s.st_size;files+=1;need(files<=max_files,'benchmark_file_budget')
            else:need(stat.S_ISDIR(s.st_mode),'benchmark_nonregular_output')
    return {'state':'unstable' if disappeared else 'stable','logical_bytes':None if disappeared else total,'disappeared_entries':disappeared}


def logical_bytes(root,max_files=100000):
    # Post-exit validation remains strict, including walk/permission errors.
    return disk_inventory(root,max_files)['logical_bytes']


def live_disk_sample(root,max_files=100000):
    return disk_inventory(root,max_files,live=True)


RESOURCE_FIELDS=['seconds','process_tree_rss_bytes','members','output_bytes','scratch_bytes',
                 'output_state','scratch_state','disk_diagnostic','disappeared_entries']


def stop_group(process):
    try:os.killpg(process.pid,signal.SIGTERM)
    except ProcessLookupError:return
    try:process.wait(timeout=1)
    except subprocess.TimeoutExpired:pass
    try:os.killpg(process.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    process.wait()


def monitor(command,*,cwd,env,work,seconds,max_bytes,cadence=.5):
    need(seconds>0 and .05<=cadence<=5,'benchmark_monitor_limits')
    start=time.monotonic();samples=[];reason=None;overhead=0.;unstable_streak=0;disk_partial=False
    with (work/'process.log').open('wb') as log:
        process=subprocess.Popen(command,cwd=cwd,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        parent=psutil.Process(process.pid)
        try:
            while True:
                tick=time.monotonic()
                if tick-start>=seconds:reason='wall_budget';break
                rss=members=0
                try:tree=[parent,*parent.children(recursive=True)]
                except psutil.NoSuchProcess:tree=[]
                for p in tree:
                    try:
                        if p.status()!=psutil.STATUS_ZOMBIE:rss+=p.memory_info().rss;members+=1
                    except (psutil.NoSuchProcess,psutil.AccessDenied):pass
                diagnostic=None
                try:
                    output=live_disk_sample(work/'output') if (work/'output').exists() else {'state':'not_observed','logical_bytes':None,'disappeared_entries':0}
                    scratch=live_disk_sample(work)
                except (OSError,ValueError) as exc:
                    # Fail closed without losing the RSS sample or public receipts.
                    diagnostic=('permission_error' if isinstance(exc,PermissionError) else
                                'safety_error' if isinstance(exc,ValueError) else 'io_error')
                    output=scratch={'state':'error','logical_bytes':None,'disappeared_entries':0}
                    reason='disk_sampling_'+diagnostic
                after=time.monotonic();overhead+=after-tick
                unstable=output['state']=='unstable' or scratch['state']=='unstable'
                disk_partial |= unstable or diagnostic is not None
                unstable_streak=unstable_streak+1 if unstable else 0
                samples.append({'seconds':after-start,'process_tree_rss_bytes':rss,'members':members,
                                'output_bytes':output['logical_bytes'],'scratch_bytes':scratch['logical_bytes'],
                                'output_state':output['state'],'scratch_state':scratch['state'],
                                'disk_diagnostic':diagnostic or ('concurrent_disappearance' if unstable else None),
                                'disappeared_entries':output['disappeared_entries']+scratch['disappeared_entries']})
                if reason:break
                if scratch['logical_bytes'] is not None and scratch['logical_bytes']>max_bytes:reason='disk_budget';break
                if unstable_streak>=3:reason='disk_sampling_unstable';break
                if process.poll() is not None:break
                time.sleep(min(cadence,max(.001,seconds-(time.monotonic()-start))))
        finally:stop_group(process)
        elapsed=time.monotonic()-start
    intervals=[(b['seconds']-a['seconds'],(a['process_tree_rss_bytes']+b['process_tree_rss_bytes'])/2) for a,b in zip(samples,samples[1:]) if a['members'] and b['members']]
    sampled=sum(dt for dt,_ in intervals)
    return {'status':'incomplete' if reason or process.returncode or disk_partial else 'completed','stop_reason':reason,'returncode':process.returncode,'wall_seconds':elapsed,
            'rss_sampled_seconds':sampled,'rss_time_weighted_mean_bytes':sum(dt*rss for dt,rss in intervals)/sampled if sampled else None,
            'rss_sampled_peak_bytes':max((s['process_tree_rss_bytes'] for s in samples),default=None),
            'scratch_sampled_peak_bytes':max((s['scratch_bytes'] for s in samples if s['scratch_bytes'] is not None),default=None),
            'output_sampled_peak_bytes':max((s['output_bytes'] for s in samples if s['output_bytes'] is not None),default=None),
            'disk_sampling_state':'partial' if disk_partial else 'complete',
            'unstable_disk_samples':sum(s['disk_diagnostic']=='concurrent_disappearance' for s in samples),
            'disk_peak_scope':'stable_observations_only_not_exact_high_water',
            'sampler_overhead_seconds':overhead,'sample_cadence_seconds':cadence,'samples':samples}


def copy_versions(source,destination,*,deadline,max_bytes,max_files=100000):
    safe_path(source);safe_path(destination,required=False);need(source.is_dir(),'missing_selected_versions');need(not destination.exists(),'staging_destination_exists')
    records=[];total=0
    for directory,dirs,names in os.walk(source,followlinks=False):
        need(time.monotonic()<deadline,'staging_wall_budget');base=Path(directory);relative=base.relative_to(source)
        for name in dirs:need(not (base/name).is_symlink(),'staging_nested_link')
        (destination/relative).mkdir(parents=True,exist_ok=True)
        for name in sorted(names):
            path=base/name;before=path.lstat();need(stat.S_ISREG(before.st_mode),'staging_nonregular_input')
            need(len(records)<max_files and total+before.st_size<=max_bytes,'staging_size_budget')
            target=destination/relative/name;h=hashlib.sha256();copied=0
            with path.open('rb') as src,target.open('xb') as out:
                while chunk:=src.read(1024*1024):
                    copied+=len(chunk);need(time.monotonic()<deadline,'staging_wall_budget');need(total+copied<=max_bytes,'staging_size_budget');out.write(chunk);h.update(chunk)
            after=path.lstat()
            need((before.st_size,before.st_mtime_ns,before.st_ino,before.st_dev)==(after.st_size,after.st_mtime_ns,after.st_ino,after.st_dev),'staging_input_changed')
            need(copied==before.st_size,'staging_copy_size');total+=copied;records.append({'path':str(relative/name),'bytes':copied,'sha256':h.hexdigest()})
    return total,records


def reviewed_parser(repo):
    def git(*flags):return subprocess.check_output(['git','-C',str(repo),*flags],text=True).strip()
    need(git('rev-parse','HEAD')==PARSER_COMMIT and not git('status','--porcelain'),'clean_frozen_parser_required')


def worker(config):
    cfg=strict_load(config);work=safe_path(cfg['work']);reviewed_parser(safe_path(cfg['parser_repo']));started=time.monotonic();records=[];total=0
    for value in cfg['forbidden_roots']:
        root=safe_path(value,required=False);need(not work.is_relative_to(root) and not root.is_relative_to(work),'worker_output_overlap')
    need(not (work/'input').exists() and not (work/'output').exists(),'worker_output_exists')
    for item in cfg['cohort']:
        paper=item['arxiv_id'];need('/' not in paper and '\\' not in paper and paper not in ('.','..'),'unsafe_cohort_id')
        source=safe_path(Path(cfg['roots'][item['range_key']])/'data'/paper/'versions')
        size,files=copy_versions(source,work/'input/data'/paper/'versions',deadline=started+cfg['staging_seconds'],max_bytes=cfg['max_bytes']-total)
        total+=size;records.append({**item,'input_bytes':size,'files':files})
    write_json(work/'staging.json',{'seconds':time.monotonic()-started,'input_bytes':total,'cohort':records})
    command=[sys.executable,'-m','parser.cli','--persistent-root',str(work/'input'),'--out',str(work/'output'),'--no-resume','--include-partial','--workers','1','--timeout','30','--quiet']
    write_json(work/'parser_command.json',{'argv':command})
    os.execve(sys.executable,command,dict(os.environ,PYTHONPATH=str(Path(cfg['parser_repo'])/'src'),CUDA_VISIBLE_DEVICES='-1',PYTHONDONTWRITEBYTECODE='1'))


def run(args):
    need(args.execute and args.frozen_confirmed and args.baseline_verified and args.report_ready,'benchmark_explicit_gates_required')
    deadline=datetime.fromisoformat(args.deadline);need(deadline.tzinfo is not None,'deadline_timezone_required')
    remaining=(deadline-datetime.now(timezone.utc)).total_seconds()
    need(remaining>3*3600 and 1<=args.max_seconds<=900 and remaining-args.max_seconds>=90*60,'deadline_gate_skip_benchmark')
    need(type(args.max_bytes) is int and 0<args.max_bytes<=2*1024**3,'benchmark_disk_limit')
    need(importlib.metadata.version('pyarrow')=='23.0.1','reviewed_pyarrow_required')
    helper_root=Path(__file__).resolve().parents[2]
    need(not subprocess.check_output(['git','-C',str(helper_root),'status','--porcelain'],text=True).strip(),'clean_helper_checkout_required')
    parser_repo=safe_path(args.parser_repo);reviewed_parser(parser_repo);snapshot=safe_path(args.snapshot)
    need(sha(snapshot/'complete.json')==args.expected_marker_sha256,'independent_snapshot_receipt_required')
    verify_snapshot(snapshot);reviewed_provenance(strict_load(snapshot/'provenance.json'))
    audit=strict_load(snapshot/'audit.json',max_bytes=64*1024**2);destination=check_destination(args.out,{'private':audit},snapshot=snapshot)
    outside_inputs(destination,producer_roots(audit))
    need(not destination.is_relative_to(parser_repo) and not parser_repo.is_relative_to(destination),'output_overlaps_parser_repo')
    cohort=choose(audit['rows'],args.per_range,args.seed);roots={s['key']:s['canonical'] for s in audit['resolved_specs']}
    from supplemental_report.preflight import frozen_roots
    forbidden=[str(p) for p in frozen_roots({'private':audit})]+[str(parser_repo),str(snapshot)]+[str(p) for p in producer_roots(audit)]
    destination.parent.mkdir(parents=True,exist_ok=True);destination.mkdir();work=destination/'work';work.mkdir()
    cfg={'work':str(work),'cohort':cohort,'roots':roots,'parser_repo':str(parser_repo),'forbidden_roots':forbidden,'staging_seconds':min(120,args.max_seconds/3),'max_bytes':args.max_bytes}
    write_json(destination/'private_config.json',cfg)
    command=[sys.executable,'-m','supplemental_deadline.benchmark','--worker',str(destination/'private_config.json')]
    started=datetime.now(timezone.utc).isoformat();env=dict(os.environ,PYTHONPATH=str(Path(__file__).resolve().parents[1]),CUDA_VISIBLE_DEVICES='-1',PYTHONDONTWRITEBYTECODE='1')
    result=monitor(command,cwd=destination,env=env,work=work,seconds=args.max_seconds,max_bytes=args.max_bytes)
    ended=datetime.now(timezone.utc).isoformat();samples=result.pop('samples')
    with (destination/'resource_samples.csv').open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=RESOURCE_FIELDS);writer.writeheader();writer.writerows(samples)
    stage=strict_load(work/'staging.json',max_bytes=64*1024**2) if (work/'staging.json').is_file() else None
    coverage=[]
    if (work/'output/coverage.csv').is_file():
        from m2_report.common import coverage as read_coverage
        try:
            verified,missing=read_coverage(work/'output/coverage.csv',{r['arxiv_id'] for r in cohort})
            need(not missing,'benchmark_missing_coverage')
            coverage=[{'arxiv_id':paper,**row} for paper,row in sorted(verified.items())]
        except (ValueError,OSError):
            result.update(status='incomplete',stop_reason=result['stop_reason'] or 'invalid_parser_coverage')
    write_json(destination/'private_result.json',{'source_marker_sha256':args.expected_marker_sha256,'exact_wrapper_command':command,'exact_parser_command':strict_load(work/'parser_command.json') if (work/'parser_command.json').is_file() else None,'cohort':cohort,'per_publication_parser_coverage':coverage})
    final_output=None
    if (work/'output').exists():
        try:final_output=logical_bytes(work/'output')
        except (OSError,ValueError):
            result.update(status='incomplete',stop_reason=result['stop_reason'] or 'final_output_validation_failed')
    complete=result['disk_sampling_state']=='complete' and result['status']=='completed' and stage is not None and (work/'output/manifest.json').is_file() and len(coverage)==len(cohort)
    public={'schema_version':1,'status':'prepared_for_review_not_released','benchmark_complete':complete,'measurement':result,'started_at':started,'finished_at':ended,
            'python':platform.python_version(),'cpu':platform.processor() or platform.machine(),'logical_cpus':os.cpu_count(),'host_ram_bytes':psutil.virtual_memory().total,
            'parser_commit':PARSER_COMMIT,'helper_commit':subprocess.check_output(['git','-C',str(Path(__file__).resolve().parents[2]),'rev-parse','HEAD'],text=True).strip(),
            'software':{n:importlib.metadata.version(n) for n in ('pyarrow','psutil')},'seed':args.seed,'sampling':'version-count strata 1/2/3+; exclude zero-version rows, hash rank, balanced by range; no size stratification or population inference',
            'selected_publications':len(cohort),'selected_by_range':dict(Counter(r['range_key'] for r in cohort)),'selected_observed_versions':sum(r['observed_versions'] for r in cohort),
            'coverage_counters_observed':{k:sum(int(r[k]) for r in coverage) for k in ('versions_total','versions_parsed','versions_empty','versions_partial','versions_pending','versions_failed','missing','gather_failed')} if coverage else None,
            'coverage_rows_observed':len(coverage),'versions_failed':sum(int(r['versions_failed']) for r in coverage) if coverage else None,
            'staging_seconds':stage['seconds'] if stage else None,'staged_input_bytes':stage['input_bytes'] if stage else None,
            'final_output_logical_bytes':final_output,
            'parser_command_template':'python -m parser.cli --persistent-root <isolated input> --out <isolated output> --no-resume --include-partial --workers 1 --timeout 30 --quiet',
            'parser_paper_seconds':{'scope':'per-publication coverage seconds, not staging-inclusive E2E','n':len(coverage),'sum':sum(float(r['seconds']) for r in coverage) if coverage else None,'mean':sum(float(r['seconds']) for r in coverage)/len(coverage) if coverage else None},
            'scope':'single CPU worker; bounded local staging plus parser and monitoring; excludes setup, prior downloads and Drive sync',
            'rss_caveat':'sampled concurrent process-tree RSS sum may double-count shared pages and miss peaks; mean only live observed intervals',
            'm1_network_benchmark':'unavailable_not_run','extrapolated_full_cohort_seconds':None}
    write_json(destination/'benchmark_review.json',public);return destination


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--worker',type=Path,help=argparse.SUPPRESS)
    p.add_argument('--snapshot',type=Path);p.add_argument('--expected-marker-sha256');p.add_argument('--parser-repo',type=Path);p.add_argument('--out',type=Path)
    p.add_argument('--deadline',default='2026-12-04T23:59:00+07:00');p.add_argument('--max-seconds',type=int,default=600);p.add_argument('--max-bytes',type=int,default=1024**3)
    p.add_argument('--per-range',type=int,default=5);p.add_argument('--seed',type=int,default=63)
    for flag in ('execute','frozen-confirmed','baseline-verified','report-ready'):p.add_argument('--'+flag,action='store_true')
    args=p.parse_args()
    if args.worker:worker(args.worker)
    else:print(run(args))


if __name__=='__main__':main()
