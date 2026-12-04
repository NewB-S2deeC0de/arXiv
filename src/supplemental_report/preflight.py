"""Frozen small-input gates, optional current inventory, sealed review results."""
from __future__ import annotations
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import importlib.metadata
import sqlite3
import re
import shutil
import time
from .common import (REPO,PINS,Inputs,child,code_binding,digest,git_info,load_pins,metric,need,receipt,safe_path,sha,utc,verify_inputs,normalized_roots,outside_inputs,scratch_directory,execution_identity)
from .m1_telemetry import audit_sessions
from .m2_coverage import read_coverage, combine
from .storage import Budgets, scan_tree, receipt_dir, selected_export_stat, historical_storage_summary


@dataclass(frozen=True)
class Spec:
    key:str
    canonical:Path
    export:Path
    ids:frozenset[str]
    recovery:Path|None=None


def authority(bounds):
    from datetime import datetime
    month=datetime.strptime(bounds['start_month'],'%Y-%m');last=datetime.strptime(bounds['end_month'],'%Y-%m');ids=[]
    need(month<=last,'invalid_assignment_months')
    while month<=last:
        key=month.strftime('%Y-%m');low=bounds['start_id'] if key==bounds['start_month'] else 1
        high=bounds['end_id'] if key==bounds['end_month'] else bounds['monthly_end_ids'].get(key)
        need(type(low) is int and type(high) is int and 1<=low<=high<=99999,'invalid_assignment_bounds')
        ids.extend(f'{month:%y%m}.{n:05d}' for n in range(low,high+1))
        month=month.replace(year=month.year+1,month=1) if month.month==12 else month.replace(month=month.month+1)
    return frozenset(ids)


def production_specs(project_root,overrides=None):
    pins=load_pins();base=Path(project_root);overrides=overrides or {};result=[]
    need(not set(overrides)-set(pins['ranges']),'unknown_range_override')
    for i,(key,pin) in enumerate(pins['ranges'].items()):
        root=base/key if i==0 else base/'datasets'/key
        recovery=base/'datasets'/key if i==0 else None
        export=base/'datasets'/key/'exports'/pin['export_id']
        o=overrides.get(key,{})
        need(not set(o)-{'canonical','recovery','export'},'unknown_path_override')
        result.append(Spec(key,Path(o.get('canonical',root)),Path(o.get('export',export)),authority(pin['range']),
                           Path(o.get('recovery',recovery)) if o.get('recovery',recovery) is not None else None))
    return result


def resolve_specs(specs,pins,production):
    need(len(specs)==4 and len({s.key for s in specs})==4 and {s.key for s in specs}==set(pins['ranges']),'four_expected_ranges_required')
    result=[];roots=[];identities=[];ids=set()
    for spec in specs:
        pin=pins['ranges'][spec.key]
        if production:
            need((spec.recovery is not None)==(spec.key==next(iter(pins['ranges']))),'recovery_scope_mismatch')
        need(re.fullmatch('[A-Za-z0-9_-]{1,128}',spec.key) is not None,'unsafe_range_key')
        need(spec.ids and not ids.intersection(spec.ids),'overlapping_assignments');ids.update(spec.ids)
        if production:need(spec.ids==authority(pin['range']) and len(spec.ids)==5000,'non_authoritative_assignment')
        canonical=safe_path(spec.canonical,allow_top_link=True)
        recovery=safe_path(spec.recovery,allow_top_link=True,required=False) if spec.recovery else None
        export_path=Path(spec.export).absolute()
        for original_root,resolved_root in ((spec.canonical,canonical),(spec.recovery,recovery)):
            if original_root is not None and export_path.is_relative_to(Path(original_root).absolute()):
                export_path=resolved_root/export_path.relative_to(Path(original_root).absolute());break
        export=safe_path(export_path,allow_top_link=True)
        need(export.name==pin['export_id'],'wrong_export_id')
        if recovery:need(recovery!=canonical and not recovery.is_relative_to(canonical) and not canonical.is_relative_to(recovery),'recovery_masquerades_as_canonical')
        for root in (canonical,recovery):
            if root is not None and root.exists():
                need(root.is_dir(),'root_not_directory');roots.append(root);r=receipt_dir(root);identities.append((r['device'],r['inode']))
        result.append(Spec(spec.key,canonical,export,spec.ids,recovery))
    need(len(set(roots))==len(roots) and len(set(identities))==len(identities),'aliased_roots')
    for i,root in enumerate(roots):need(not any(root.is_relative_to(r) or r.is_relative_to(root) for r in roots[i+1:]),'nested_roots')
    return result


def markers(specs):
    result={}
    for spec in specs:
        for root in (spec.canonical,spec.recovery):
            if root is None or not root.exists():continue
            for parts in [('progress','active_run.json'),('parsed','parser.lock'),('parsed','.lock'),('parsed','active_run.json')]:
                path=child(root,*parts,required=False);need(not path.exists(),'active_writer_marker')
            result[str(root)]=receipt_dir(root)
    return result


def config_identity(specs,handoffs,pin_path,production,limits,budgets,rehash_m2_manifests=False,expected_revision=None):
    return {'specs':[{'key':s.key,'canonical':str(Path(s.canonical).absolute()),'recovery':str(Path(s.recovery).absolute()) if s.recovery else None,
                     'export':str(Path(s.export).absolute()),'ids':sorted(s.ids)} for s in specs],
            'handoffs':{k:str(Path(v).absolute()) for k,v in handoffs.items()},'pin_path':str(Path(pin_path).absolute()),'production':production,
            'input_limits':limits,'storage_budgets':asdict(budgets),'rehash_m2_manifests':rehash_m2_manifests,'expected_revision':expected_revision}


def inventory(specs,*,inspect_session_metadata=False):
    """Only direct stat + optional bounded session summary/checkpoint inspection."""
    result=[]
    for s in specs:
        root=safe_path(s.canonical,allow_top_link=True)
        row={'range':s.key,'parsed':{n:receipt(child(root,'parsed',n,required=False)) for n in ('elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv','manifest.json','bibtex_audit.json','checkpoint.json','errors.json')},'session_directory_count':0}
        for runtime in (root,s.recovery):
            if runtime is None or not Path(runtime).exists():continue
            runtime=safe_path(runtime,allow_top_link=True)
            directory=safe_path(Path(runtime)/'metrics',required=False)
            if not directory.exists():continue
            for i,p in enumerate(directory.iterdir()):
                need(i<10_000,'session_directory_budget');need(not p.is_symlink(),'linked_session')
                if p.is_dir():
                    row['session_directory_count']+=1
                    if inspect_session_metadata:
                        inputs=Inputs(max_bytes=2*1024**2,total_bytes=64*1024**2)
                        for n in ('summary.json','checkpoint.json'):
                            obj=inputs.json(child(p,n,required=False),optional=True)
                            if obj:row.setdefault('session_metadata_private',[]).append({k:obj.get(k) for k in ('run_id','incomplete','wall_seconds','started_at','finished_at','last_sample_at')})
        result.append(row)
    return result


def files_in_bundle(root, expected=None):
    root=safe_path(root);files=set();dirs=0;seen_dirs=set()
    for directory,subdirs,names in os.walk(root,followlinks=False):
        dirs+=1;seen_dirs.add(Path(directory).relative_to(root).as_posix());need(dirs<=10 and len(subdirs)<=4 and len(names)<=16,'bundle_inventory_budget')
        for name in subdirs+names:need(not (Path(directory)/name).is_symlink(),'bundle_symlink')
        for name in names:files.add((Path(directory)/name).relative_to(root).as_posix())
    if expected is not None:
        allowed={'.'}
        for name in expected:
            allowed.update(p.as_posix() for p in Path(name).parents)
        need(seen_dirs==allowed,'bundle_directory_whitelist')
    return files


def verify_handoff(root,expected,inputs):
    root=safe_path(root);need(len(expected)==12 and files_in_bundle(root,expected)==set(expected),'handoff_whitelist')
    need(sum((root/name).stat().st_size for name in expected)<=10_000_000,'handoff_size_budget')
    docs={}
    for name,h in expected.items():
        inputs.track(root/name,h)
        if name.endswith('.json'):docs[name]=inputs.json(root/name,h)
    return docs


def export_inputs(spec,pin,inputs):
    manifest=inputs.json(spec.export/'manifest.json',pin['export_manifest_sha256'])
    need(manifest['schema_version']==3 and type(manifest['schema_version']) is int,'unsupported_export_schema')
    need(manifest['run_id']==pin['export_id'] and manifest['assigned_ids']==len(spec.ids),'export_identity')
    population=hashlib.sha256(json.dumps(sorted(spec.ids)).encode()).hexdigest()
    need(manifest['input_fingerprint']==population and manifest['schema_fingerprint']==pin['schema_fingerprint'],'export_population_schema')
    need(set(manifest['contributing_run_ids'])==set(pin['run_ids']) and len(manifest['contributing_run_ids'])==len(pin['run_ids']),'export_session_scope')
    need(manifest.get('missing_expected_jobs')==0,'missing_selected_jobs')
    for n in ('run_metrics.json','paper_metrics.csv'):need(n in manifest['checksums'],'missing_export_binding')
    runs=inputs.json(spec.export/'run_metrics.json',manifest['checksums']['run_metrics.json'])
    need(len(runs)==len(pin['run_ids']) and {r['run_id'] for r in runs}==set(pin['run_ids']),'frozen_run_id_mismatch')
    path=spec.export/'paper_metrics.csv';inputs.track(path,manifest['checksums']['paper_metrics.csv'])
    # Pinned producer schema 3 has these exact population columns.
    fields=('arxiv_id','discovery_status','metadata_exported','references_status','reference_count','discovery_attempts','references_attempts','reference_count_scope','references_status_scope','reference_versions_total','reference_versions_succeeded')
    ids=set()
    for row in inputs.csv(path,fields):
        need(row['arxiv_id'] in spec.ids and row['arxiv_id'] not in ids,'export_population_rows');ids.add(row['arxiv_id'])
    need(ids==spec.ids,'export_population_missing')
    return runs


def preflight(specs,handoffs,*,frozen_confirmed=False,production=True,pin_path=PINS,input_limits=None,storage_budgets=Budgets(),additional_evidence=(),rehash_m2_manifests=False,expected_revision=None):
    need(frozen_confirmed is True,'operator_freeze_attestation_required')
    need(not additional_evidence,'additional_evidence_requires_separately_reviewed_adapter')
    started=time.monotonic();pins=load_pins(pin_path,production=production)
    execution=execution_identity(expected_revision) if production else None
    code_start=git_info()
    need(type(rehash_m2_manifests) is bool,'invalid_manifest_hash_option')
    original=config_identity(specs,handoffs,pin_path,production,input_limits or {},storage_budgets,rehash_m2_manifests,expected_revision)
    specs=resolve_specs(specs,pins,production);root_state=markers(specs)
    inputs=Inputs(**(input_limits or {}));inputs.track(pin_path)
    need(set(handoffs)=={'m1','m2'},'two_frozen_handoffs_required')
    docs={m:verify_handoff(handoffs[m],pins['handoffs'][m],inputs) for m in ('m1','m2')}
    p1=docs['m1']['provenance.json'];p2=docs['m2']['provenance.json']
    need(p1['source_commit']==pins['m1_producer'] and p1['dirty'] is False,'m1_frozen_producer')
    need(p2['schema_version']==1 and p2['code']==pins['m2_producer'],'m2_frozen_producer')
    parts={};rows_private={};telemetry_private={};all_runs=set()
    for spec in specs:
        print(f'[supplemental] {spec.key}: frozen small-input gates',flush=True)
        key=spec.key;pin=pins['ranges'][key]
        for ms in ('m1','m2'):
            count=docs[ms][f'per_range/{key}/summary.json']['coverage']['assigned_papers']
            need(count==len(spec.ids),'frozen_assignment_mismatch')
        r2=p2['ranges'][key];need(r2['input_sha256']==pin['m2_inputs'] and r2['core']=='verified' and r2['include_partial']==pin['include_partial'],'inherited_m2_lineage_mismatch')
        runs=export_inputs(spec,pin,inputs)
        need(not all_runs.intersection(pin['run_ids']),'duplicate_runs_across_ranges');all_runs.update(pin['run_ids'])
        m1part=docs['m1'][f'per_range/{key}/summary.json']
        need(m1part['provenance']['export_run_id']==pin['export_id'] and m1part['provenance']['export_manifest_sha256']==pin['export_manifest_sha256'],'m1_per_range_export_mismatch')
        need(set(m1part['provenance']['run_ids'])==set(pin['run_ids']),'m1_handoff_session_mismatch')
        if rehash_m2_manifests:
            inputs.track(child(spec.canonical,'parsed','manifest.json'),pin['m2_inputs']['manifest.json'],large_hash_only=True)
        coverage,rows=read_coverage(child(spec.canonical,'parsed','coverage.csv'),pin['m2_inputs']['coverage.csv'],spec.ids,inputs,
                 docs['m2'][f'per_range/{key}/summary.json'],docs['m2'][f'per_range/{key}/distributions.json'])
        roots=[spec.canonical]+([spec.recovery] if spec.recovery and spec.recovery.exists() else [])
        telemetry,private=audit_sessions(roots,runs,spec.ids,inputs,m1part['performance'])
        parts[key]={'m2_coverage':coverage,'m1_telemetry':telemetry};rows_private[key]=rows;telemetry_private[key]=private
    total=sum(len(s.ids) for s in specs)
    for ms in ('m1','m2'):need(docs[ms]['summary.json']['coverage']['assigned_papers']==total,'group_assignment_mismatch')
    coverage=combine([p['m2_coverage'] for p in parts.values()],docs['m2']['summary.json'],docs['m2']['distributions.json'])
    inputs.verify();need(markers(specs)==root_state,'runtime_changed_during_preflight')
    frozen_m1=docs['m1']['summary.json']['performance']
    candidate_parts=[p['m1_telemetry']['observed_candidate_metrics'] for p in parts.values()]
    sampled_seconds=sum(p['rss_sampled_seconds'] for p in candidate_parts)
    weighted_area=sum((p['rss_time_weighted_mean_bytes'] or 0)*p['rss_sampled_seconds'] for p in candidate_parts)
    paper_n=sum(p['paper_observed_span_sample_count'] for p in candidate_parts)
    candidate_group={'scope':'current_matching_frozen_receipt_observations_only','evidence':'observed_partial',
                     'resource_sample_count':sum(p['resource_sample_count'] for p in candidate_parts),'rss_sampled_seconds':sampled_seconds,
                     'rss_time_weighted_mean_bytes':weighted_area/sampled_seconds if sampled_seconds else None,
                     'rss_peak_bytes':max((p['rss_peak_bytes'] for p in candidate_parts if p['rss_peak_bytes'] is not None),default=None),
                     'paper_observed_span_sample_count':paper_n,
                     'paper_observed_span_mean_seconds':sum((p['paper_observed_span_mean_seconds'] or 0)*p['paper_observed_span_sample_count'] for p in candidate_parts)/paper_n if paper_n else None}
    public_m1={'schema_version':1,'evidence':'verified_frozen','baseline':{k:v for k,v in frozen_m1.items() if not k.endswith('_run_ids')},
               'candidate_group':candidate_group,'availability':dict(sum((Counter(p['m1_telemetry']['availability']) for p in parts.values()),Counter())),
               'per_range':{k:p['m1_telemetry'] for k,p in parts.items()},'conclusion':'no_new_complete_telemetry',
               'api_wait_seconds':None,'effective_crawler_seconds':None,'mean_active_seconds_per_assigned_paper':None,
               'caveat':'Frozen baseline unchanged. New observations are scoped candidates, not amendments to historical run coverage.'}
    code=git_info()
    need(code==code_start,'code_changed_during_preflight')
    if production:need(execution_identity(expected_revision)==execution,'execution_changed_during_preflight')
    provenance={'schema_version':1,'production':production,'code':code,'python':platform.python_version(),'software':{'pyarrow':importlib.metadata.version('pyarrow'),'sqlite':sqlite3.sqlite_version},'oracle_report_commit':pins['report_commit'],
                'm1_producer':pins['m1_producer'],'m2_producer_commit':pins['m2_producer']['commit'],'pins_sha256':sha(pin_path),
                'consumed_input_sha256':sorted({v['sha256'] for v in inputs.files.values() if v['sha256']}),
                'm2_lineage':'inherited_tables_and_direct_manifest_rehash' if rehash_m2_manifests else 'inherited_verified_snapshot_only_no_parquet_or_manifest_rehash','coverage':'directly_verified_frozen',
                'config_hash':digest(original),'freeze_attestation':True,'aggregator_seconds':time.monotonic()-started,
                'observed_at':utc(),'aggregator_scope':'supplemental_not_crawler_parser_benchmark','limitations':['FUSE receipts do not prove absence of remote writers.','No full pipeline wall or worker memory benchmark.','No historical version membership or semantic QC.','Recovery virtual cohort bytes unavailable.']}
    result={'schema_version':1,'summary':{'schema_version':1,'production':production,'assigned_papers':total,'m1_conclusion':'no_new_complete_telemetry','m2_coverage_evidence':'verified_frozen','storage_state':'unavailable'},
            'm1_telemetry':public_m1,'m2_coverage':coverage,'storage':{'schema_version':1,'historical_frozen':historical_storage_summary(pins.get('historical_storage',{})),'state':'unavailable','covered_ranges':0,'complete_logical_bytes':None,'per_range':{}},
            'per_range':parts,'provenance':provenance,'private':{'execution':execution,'config':original,'resolved_specs':[{'key':s.key,'canonical':str(s.canonical),'export':str(s.export),'recovery':str(s.recovery) if s.recovery else None,'ids':sorted(s.ids)} for s in specs],
            'inputs':inputs.files,'root_state':root_state,'rows':rows_private,'telemetry':telemetry_private,'storage_receipts':{},'created_at':utc()},'blockers':[]}
    return sealed(result)


def sealed(result):
    result['provenance']['evidence_seal']=digest({k:result[k] for k in ('summary','m1_telemetry','m2_coverage','storage','per_range')})
    result['seal']=digest({k:v for k,v in result.items() if k!='seal'});return result


def validate_result(result,config_hash=None):
    need(result['seal']==digest({k:v for k,v in result.items() if k!='seal'}),'stale_or_edited_result')
    need(code_binding()==result['provenance']['code']['module_hashes'],'code_changed_after_preflight')
    if result['provenance']['production']:
        need(execution_identity(result['private']['config']['expected_revision'])==result['private']['execution'],'execution_changed_after_preflight')
    if config_hash is not None:need(config_hash==result['provenance']['config_hash'],'stale_config')
    verify_inputs(result['private']['inputs'])
    pins=load_pins(result['private']['config']['pin_path'],production=result['provenance']['production'])
    specs=[Spec(s['key'],Path(s['canonical']),Path(s['export']),frozenset(s['ids']),Path(s['recovery']) if s['recovery'] else None) for s in result['private']['resolved_specs']]
    need(markers(specs)==result['private']['root_state'],'root_changed_after_preflight')
    original=result['private']['config']
    originals=[Spec(s['key'],Path(s['canonical']),Path(s['export']),frozenset(s['ids']),Path(s['recovery']) if s['recovery'] else None) for s in original['specs']]
    resolved=resolve_specs(originals,pins,result['provenance']['production'])
    need([(s.key,s.canonical,s.export,s.recovery) for s in resolved]==[(s.key,s.canonical,s.export,s.recovery) for s in specs],'root_resolution_changed')
    return specs


def frozen_roots(result):
    roots=[REPO]
    for spec in result['private']['resolved_specs']:
        roots.extend(spec[k] for k in ('canonical','recovery','export') if spec[k])
    roots.extend(result['private']['config']['handoffs'].values())
    return normalized_roots(roots)


def scan_storage(result,key,*,scratch_parent=None,progress=print):
    specs=validate_result(result);need(key in {s.key for s in specs},'unknown_range')
    roots=frozen_roots(result)
    scratch=outside_inputs(scratch_parent or '/tmp',roots,scratch_parent=True)
    budgets=Budgets(**result['private']['config']['storage_budgets'])
    need(shutil.disk_usage(scratch).free>=budgets.scratch_bytes,'insufficient_scratch')
    s=next(s for s in specs if s.key==key);config_hash=result['provenance']['config_hash']
    with scratch_directory(scratch,roots,prefix='supplemental-scan-') as work:
        scans={'canonical':scan_tree(s.canonical,s.ids,config_hash=config_hash,budgets=budgets,scratch_parent=work,progress=progress,selected_export_id=s.export.name)}
        if s.recovery:scans['recovery']=scan_tree(s.recovery,s.ids,config_hash=config_hash,budgets=budgets,scratch_parent=work,recovery=True,progress=progress,selected_export_id=s.export.name)
    validate_result(result)
    # Store keyed paths/digests only privately; public scan aggregates omit root receipts/digests.
    result['private']['storage_receipts'][key]=scans
    clean={name:{k:v for k,v in scan.items() if k not in ('root_receipt','stat_digest','export_subtotals_nonadditive')} for name,scan in scans.items()}
    clean['selected_export_nonadditive']=selected_export_stat(s.export)
    clean['virtual_recovery_overlay_bytes']=None
    result['storage']['per_range'][key]=clean
    all_scans=result['storage']['per_range'];complete=len(all_scans)==4 and all(v['canonical']['state']=='complete' and v.get('recovery',{'state':'complete'})['state'] in ('complete','not_present') for v in all_scans.values())
    result['storage'].update(state='complete' if complete else 'partial',covered_ranges=len(all_scans),
                            complete_logical_bytes=sum(v['canonical']['complete_logical_bytes'] for v in all_scans.values()) if complete else None,
                            scope='canonical_trees_including_separate_parsed_categories_recovery_excluded',historical_peak_bytes=None,
                            observation='sequential_one_pass_intervals_not_one_simultaneous_snapshot',observed_bytes_lower_bound=sum(v['canonical']['observed_bytes_lower_bound'] for v in all_scans.values()))
    categories=Counter()
    for part in all_scans.values():
        for category,values in part['canonical']['categories'].items():categories[category]+=values['observed_bytes_lower_bound']
    result['storage']['current_categories']={k:{'complete_logical_bytes':v if complete else None,'observed_bytes_lower_bound':v,'covered_ranges':len(all_scans)} for k,v in sorted(categories.items())}
    direct_sum=sum(sum(part['canonical'].get('direct_parsed_bytes',{}).values()) for part in all_scans.values())
    prior=result['storage'].get('historical_frozen',{}).get('prior_stat_checkpoint',{})
    result['storage']['direct_parsed_present_bytes']=direct_sum if complete else None
    result['storage']['direct_stat_drift_bytes']={'direction':'increase' if direct_sum>=prior['direct_present_bytes'] else 'decrease','absolute_bytes':abs(direct_sum-prior['direct_present_bytes']),'scope':'current_stat_vs_prior_stat_not_content_mutation_evidence'} if complete and 'direct_present_bytes' in prior else None
    result['summary']['storage_state']=result['storage']['state']
    return sealed(result)
