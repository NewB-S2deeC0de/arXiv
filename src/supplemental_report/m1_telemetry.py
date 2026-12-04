"""Strict adapter for producer 768f065; never invokes crawler reporting helpers."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from .common import ReportError, child, close, need, number, timestamp

ARTIFACTS=('environment.json','checkpoint.json','summary.json','resources.csv','paper_metrics.csv','events.jsonl')


def numeric_text(value):
    need(isinstance(value,str) and value.strip() not in ('','True','False'),'invalid_measurement')
    try:return number(float(value))
    except ValueError as exc:raise ReportError('invalid_measurement') from exc


def chronology(row):
    start=timestamp(row['started_at']) if row.get('started_at') else None
    for field in ('finished_at','last_sample_at'):
        if row.get(field):
            timestamp(row[field]);need(start is not None,'session_start_missing')
    if row.get('wall_seconds') is not None:number(row['wall_seconds'])
    need(row.get('incomplete') is None or type(row['incomplete']) is bool,'invalid_incomplete')
    return start


class ClockObservations:
    """UTC is captured separately from monotonic elapsed in the actual producer."""
    def __init__(self,run):
        self.start=chronology(run);self.previous=None
        self.values={'utc_samples':0,'utc_backwards_steps':0,'utc_before_start_samples':0,
                     'max_absolute_utc_elapsed_difference_seconds':None,
                     'receipt_utc_order_reversed':bool(self.start and any(timestamp(run[k])<self.start for k in ('finished_at','last_sample_at') if run.get(k))),
                     'scope':'independent_utc_capture_not_an_interval_validity_gate'}

    def observe(self,instant,elapsed):
        self.values['utc_samples']+=1
        if self.previous is not None and instant<self.previous:self.values['utc_backwards_steps']+=1
        if self.start:
            delta=(instant-self.start).total_seconds()
            self.values['utc_before_start_samples']+=int(delta<0)
            difference=abs(delta-elapsed)
            self.values['max_absolute_utc_elapsed_difference_seconds']=max(self.values['max_absolute_utc_elapsed_difference_seconds'] or 0,difference)
        self.previous=instant


def resources(path,run,inputs):
    area=duration=0.;samples=intervals=0;peak=None;previous=None;last=0
    clock=ClockObservations(run)
    for row in inputs.csv(path,('elapsed_seconds','utc','rss_bytes','disk_bytes')):
        elapsed=numeric_text(row['elapsed_seconds']);rss=numeric_text(row['rss_bytes'])
        if row['disk_bytes']!='':numeric_text(row['disk_bytes'])
        instant=timestamp(row['utc'])
        clock.observe(instant,elapsed)
        if previous:
            need(elapsed>previous[0],'resource_interval_order')
            dt=elapsed-previous[0];area+=previous[1]*dt;duration+=dt;intervals+=1
        previous=(elapsed,rss,instant);samples+=1;peak=max(peak or 0,rss);last=elapsed
    return {'samples':samples,'positive_intervals':intervals,'sampled_seconds':duration,'rss_area':area,
            'mean_rss_bytes':area/duration if duration else None,'sampled_peak_bytes':peak,'last_elapsed':last,'clock_quality':clock.values}


def events(path,run_id,run,inputs):
    inputs.track(path);last=-1.;count=invalid=0;lower=upper=None;pending=set();waits=Counter();state='valid'
    clock=ClockObservations(run)
    with Path(path).open('rb') as stream:
        while True:
            line=stream.readline(inputs.limits['line_bytes']+1)
            if not line:break
            need(len(line)<=inputs.limits['line_bytes'],'event_line_budget')
            count+=1;need(count<=inputs.limits['max_rows'],'event_row_budget')
            try:
                def pairs(items):
                    result={}
                    for k,v in items:need(k not in result,'duplicate_event_key');result[k]=v
                    return result
                event=json.loads(line,object_pairs_hook=pairs,parse_constant=lambda _: (_ for _ in ()).throw(ReportError('nonfinite_event')))
            except (json.JSONDecodeError,UnicodeError):
                invalid+=1
                if not line.endswith(b'\n') and not stream.read(1):state='partial';break
                raise ReportError('malformed_interior_event')
            need(isinstance(event,dict) and event.get('run_id')==run_id,'event_run_identity')
            if 'seconds' in event:number(event['seconds'])
            elapsed=number(event.get('elapsed_seconds'));need(elapsed>=last,'event_elapsed_order');last=elapsed
            if event.get('utc'):
                clock.observe(timestamp(event['utc']),elapsed)
            jobs=event.get('jobs') or ([event['job']] if event.get('job') else [])
            need(isinstance(jobs,list),'invalid_event_jobs')
            if any(isinstance(j,list) and len(j)>=3 and j[2]=='discovery' for j in jobs):
                lower=elapsed if lower is None else lower;upper=elapsed
            if event.get('event') in ('waiting','wait_end'):
                service,category=event.get('service'),event.get('wait_category')
                if service not in ('arxiv','s2') or category not in ('pacing','rate_limit'):
                    state='unverified';continue
                key=json.dumps([service,category,event.get('job'),event.get('jobs'),event.get('reason')],sort_keys=True)
                if event['event']=='waiting':
                    if key in pending:state='unverified'
                    pending.add(key)
                elif key not in pending:state='unverified'
                else:
                    pending.remove(key);waits[service+'_'+category]+=number(event.get('seconds'))
    inputs.track(path)
    binding=run.get('wait_events_coverage')
    complete=(state=='valid' and not pending and run.get('incomplete') is False and isinstance(binding,dict)
              and binding.get('complete') is True and binding.get('unit')=='seconds'
              and type(binding.get('event_count')) is int and binding['event_count']==count
              and binding.get('sha256')==inputs.files[str(Path(path).resolve())]['sha256'])
    return {'state':state,'event_count':count,'invalid_lines':invalid,'last_elapsed':None if last<0 else last,
            'discovery_span':upper-lower if lower is not None and state=='valid' else None,
            'api_wait_seconds':dict(waits) if complete else None,'wait_coverage_complete':complete,'clock_quality':clock.values}


def audit_sessions(roots,runs,assigned_ids,inputs,baseline):
    need(isinstance(runs,list) and all(isinstance(r,dict) for r in runs),'invalid_run_metrics')
    frozen={r.get('run_id'):r for r in runs}
    need(len(frozen)==len(runs) and all(isinstance(k,str) and re.fullmatch('[A-Za-z0-9_-]{1,128}',k) for k in frozen),'duplicate_or_unsafe_run_id')
    availability=Counter({k:0 for k in (*ARTIFACTS,'expected_runs','observed_runs','matching_frozen_receipt','complete_wall','incomplete_wall','missing_wall','runs_positive_resource_intervals','logs_valid','logs_partial','logs_unverified','paper_metrics_rows')});private={};environment_fields=Counter({k:0 for k in ('python','packages','cpu_count','ram_available_bytes','disk_free_bytes','authentication','config','started_at')});paper_spans=defaultdict(float);area=duration=0.;sample_count=0;peaks=[];discovery=[];ignored=set()
    for root in roots:
        metrics=child(root,'metrics',required=False)
        if metrics.exists():
            # Immediate directories only, bounded; never recursively inventory here.
            for i,path in enumerate(metrics.iterdir()):
                need(i<10_000,'session_directory_budget');need(not path.is_symlink(),'linked_session')
                if path.is_dir() and path.name not in frozen:ignored.add(path.name)
    for run_id,run in frozen.items():
        chronology(run);selected={};states={};matching=False;candidates=0
        for name in ARTIFACTS:
            copies=[]
            for root in roots:
                path=child(root,'logs' if name=='events.jsonl' else 'metrics',run_id,name,required=False)
                if inputs.track(path,optional=True):copies.append(path)
            digests={inputs.files[str(p.resolve())]['sha256'] for p in copies}
            need(len(digests)<=1,'conflicting_session_artifact_copies')
            if not copies:states[name]='not_present';continue
            selected[name]=copies[0];states[name]='present';availability[name]+=1
            if name in ('summary.json','checkpoint.json'):
                record=inputs.json(copies[0]);need(record.get('run_id')==run_id,'session_receipt_run_mismatch');chronology(record)
                if record==run:matching=True
                else:candidates+=1;states[name]='candidate_not_frozen'
            elif name=='environment.json':
                env=inputs.json(copies[0]);need(env.get('run_id')==run_id,'environment_run_mismatch')
                for field in environment_fields:environment_fields[field]+=int(field in env)
        availability['expected_runs']+=1;availability['observed_runs']+=int(bool(selected));availability['matching_frozen_receipt']+=int(matching)
        wall=run.get('wall_seconds');complete=wall is not None and run.get('incomplete') is False
        availability['complete_wall' if complete else 'incomplete_wall' if wall is not None else 'missing_wall']+=1
        resources_observed=logs_observed=None;papers=0
        if matching:
            if 'resources.csv' in selected:
                try:resources_observed=resources(selected['resources.csv'],run,inputs)
                except ReportError as exc:raise ReportError('optional_resources_'+str(exc)) from exc
                area+=resources_observed['rss_area'];duration+=resources_observed['sampled_seconds'];sample_count+=resources_observed['samples']
                if resources_observed['sampled_peak_bytes'] is not None:peaks.append(resources_observed['sampled_peak_bytes'])
                availability['runs_positive_resource_intervals']+=int(resources_observed['positive_intervals']>0)
            if 'events.jsonl' in selected:
                try:logs_observed=events(selected['events.jsonl'],run_id,run,inputs)
                except ReportError as exc:raise ReportError('optional_events_'+str(exc)) from exc
                availability['logs_'+logs_observed['state']]+=1
                if logs_observed['discovery_span'] is not None:discovery.append(logs_observed['discovery_span'])
            if 'paper_metrics.csv' in selected:
                seen=set()
                for row in inputs.csv(selected['paper_metrics.csv'],('arxiv_id','run_id','elapsed_seconds','complete')):
                    need(row['run_id']==run_id and row['arxiv_id'] in assigned_ids and row['arxiv_id'] not in seen,'paper_timing_identity')
                    need(row['complete'] in ('True','False'),'paper_timing_complete_type')
                    seen.add(row['arxiv_id']);paper_spans[row['arxiv_id']]+=numeric_text(row['elapsed_seconds']);papers+=1
        availability['paper_metrics_rows']+=papers
        last=max([x for x in ((resources_observed or {}).get('last_elapsed'),(logs_observed or {}).get('last_elapsed')) if x is not None],default=None)
        private[run_id]={'artifacts':states,'matching_frozen_receipt':matching,'candidate_receipts':candidates,'wall_seconds':wall,
                         'complete_wall':complete,'observed_last_elapsed_lower_bound':last,'wall_discrepancy':last-wall if last is not None and wall is not None else None,
                         'resources':resources_observed,'events':logs_observed,'paper_rows':papers}
    wall_values=[r['wall_seconds'] for r in runs if r.get('wall_seconds') is not None]
    observed={'resource_sample_count':sample_count,'rss_sampled_seconds':duration,'rss_time_weighted_mean_bytes':area/duration if duration else None,
              'rss_peak_bytes':max(peaks,default=None),'paper_observed_span_sample_count':len(paper_spans),
              'paper_observed_span_mean_seconds':sum(paper_spans.values())/len(paper_spans) if paper_spans else None,
              'discovery_observed_span_seconds':sum(discovery) if discovery else None,'active_wall_seconds':sum(wall_values) if wall_values else None}
    comparisons={}
    for key,v in observed.items():
        expected=baseline.get(key)
        try:close(v,expected);comparisons[key]='matches_frozen_aggregate'
        except ReportError:comparisons[key]='candidate_or_missing_differs_from_frozen'
    wait_complete=bool(private) and all((r['events'] or {}).get('wait_coverage_complete') for r in private.values())
    wait_totals=Counter()
    if wait_complete:
        for r in private.values():wait_totals.update(r['events']['api_wait_seconds'])
    public={'schema_version':1,'evidence':'observed_partial','scope':'frozen_contributing_sessions_only','units':{'availability':'runs_or_artifacts','wall_discovery_paper':'seconds','rss':'bytes','rss_sampled_duration':'seconds'},'denominator':len(runs),'cohort':'exact_frozen_contributing_run_ids','time_window':'frozen_sessions_with_current_files','availability':dict(availability),
            'clock_quality':{artifact:{'utc_samples':sum((r[artifact] or {}).get('clock_quality',{}).get('utc_samples',0) for r in private.values()),
                                  'utc_backwards_steps':sum((r[artifact] or {}).get('clock_quality',{}).get('utc_backwards_steps',0) for r in private.values()),
                                  'max_absolute_utc_elapsed_difference_seconds':max(((r[artifact] or {}).get('clock_quality',{}).get('max_absolute_utc_elapsed_difference_seconds') for r in private.values() if (r[artifact] or {}).get('clock_quality',{}).get('max_absolute_utc_elapsed_difference_seconds') is not None),default=None),
                                  'scope':'diagnostics_only_monotonic_metrics_remain_candidate'} for artifact in ('resources','events')},
            'environment_field_presence_only':dict(environment_fields),'ignored_noncontributing_runs':len(ignored),'observed_candidate_metrics':observed,'comparison_to_frozen':comparisons,
            'api_wait_seconds':dict(wait_totals) if wait_complete else None,'api_wait_coverage_complete':wait_complete,
            'effective_crawler_seconds':None,'mean_active_seconds_per_assigned_paper':None,
            'conclusion':'no_new_complete_telemetry','baseline_preserved':True,
            'caveat':'Current telemetry remains separate candidate evidence even when aggregate values match. Frozen receipt matches gate observations. Sampled RSS includes process and children, may miss spikes/shared pages; no extrapolation or wait subtraction.'}
    return public,private
