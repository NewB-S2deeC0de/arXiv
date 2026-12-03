"""Read-only M2 inventory, content verification, aggregation and frozen lineage."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import re
from pathlib import Path
import shutil
import tempfile
import time
import psutil
from .common import COUNTERS, FILES, ReportError, coverage, hexhash, need, number, receipt, sha, strict_load
from .manifest import stream_manifest
from .metrics import scan_tables, distribution, combine_histograms

REPO = Path(__file__).resolve().parents[2]
RANGES = (
 ('2024-10_23025_to_2024-11_03798','2024-10',23025,'2024-11',3798,{'2024-10':24226}),
 ('2024-11_18799_to_2024-12_03847','2024-11',18799,'2024-12',3847,{'2024-11':19951}),
 ('2025-04_02523_to_2025-04_07522','2025-04',2523,'2025-04',7522,{}),
 ('2025-05_05666_to_2025-05_10665','2025-05',5666,'2025-05',10665,{}),
)


def assigned_ids(start_month, start_id, end_month, end_id, monthly_end_ids):
    from datetime import datetime
    first = datetime.strptime(start_month,'%Y-%m'); last=datetime.strptime(end_month,'%Y-%m')
    need(first<=last,'range_month_order')
    need(type(start_id) is int and type(end_id) is int and 1<=start_id<=99999 and 1<=end_id<=99999,'range_serial')
    ids=[];month=first
    while month<=last:
        key=month.strftime('%Y-%m'); low=start_id if month==first else 1
        high=end_id if month==last else monthly_end_ids.get(key)
        need(type(high) is int and low<=high<=99999,'monthly_bound_required')
        ids.extend(f'{month:%y%m}.{i:05d}' for i in range(low,high+1))
        month=month.replace(year=month.year+1,month=1) if month.month==12 else month.replace(month=month.month+1)
    return frozenset(ids)


@dataclass(frozen=True)
class RangeSpec:
    key: str
    parsed_root: Path
    ids: frozenset[str]
    downstream_member: str | None = None
    approved_partial: bool = False


def production_specs(project_root, overrides=None):
    overrides=overrides or {};base=Path(project_root)
    need(not set(overrides)-{r[0] for r in RANGES},'unknown_range_override')
    specs=[]
    for i,(key,*args) in enumerate(RANGES):
        # First range deliberately uses original shortcut, never recovery datasets tree.
        default=base/key/'parsed' if i==0 else base/'datasets'/key/'parsed'
        root=Path(overrides.get(key,default))
        specs.append(RangeSpec(key,root,assigned_ids(*args)))
    return specs


def check_specs(specs, *, production=True):
    need(len(specs)==4 and len({s.key for s in specs})==4,'four_distinct_ranges_required')
    need(all(isinstance(s.key,str) and re.fullmatch('[A-Za-z0-9_-]{1,128}',s.key) for s in specs),'unsafe_range_key')
    roots=[Path(s.parsed_root).resolve() for s in specs]
    need(len(set(roots))==4,'duplicate_physical_root')
    for i,a in enumerate(roots):
        need(not any(a.is_relative_to(b) or b.is_relative_to(a) for b in roots[i+1:]),'nested_physical_roots')
    existing=[(p.stat().st_dev,p.stat().st_ino) for p in roots if p.exists()]
    need(len(existing)==len(set(existing)),'duplicate_physical_root')
    all_ids=set()
    for s in specs:
        need(s.ids and not all_ids.intersection(s.ids),'overlapping_assignments')
        all_ids.update(s.ids)
    if production:
        expected={key:assigned_ids(*args) for key,*args in RANGES}
        need({s.key:s.ids for s in specs}==expected,'non_authoritative_assignments')
        need(all(len(s.ids)==5000 for s in specs),'assigned_count')
    return roots


def inventory(specs, *, production=True, inspect_manifests=False):
    roots=check_specs(specs,production=production);rows=[]
    for spec,root in zip(specs,roots):
        files={name:{'status':'not_checked' if receipt(root/name) else 'not_present','receipt':receipt(root/name)} for name in FILES}
        row={'range':spec.key,'resolved_root_private':str(root),'files':files}
        if inspect_manifests and files['manifest.json']['receipt']:
            try:
                manifest=stream_manifest(root/'manifest.json')
                row['manifest']={'status':'not_checked','fields':manifest,'missing_fields':sorted(__import__('m2_report.manifest',fromlist=['SCALARS']).SCALARS-manifest.keys())}
            except ReportError as exc:row['manifest']={'status':'unsupported','reason':str(exc)}
        rows.append(row)
    return rows


def reconcile(manifest, rows, table_counts, *, approved_partial):
    number(manifest['papers_processed'],integer=True)
    need(manifest['papers_processed']==len(rows),'manifest_processed_mismatch')
    need(manifest['diagnostic_counts']['validation.errors']==0,'manifest_validation_errors_present')
    if 'validation.publications_checked' in manifest:
        number(manifest['validation.publications_checked'],integer=True)
        need(manifest['validation.publications_checked']==len(rows),'validation_publication_count_mismatch')
    number(manifest['papers_total'],integer=True)
    need(manifest['papers_total']>=len(rows) if approved_partial else manifest['papers_total']==len(rows),'manifest_total_mismatch')
    if 'read_only_m1' in manifest: need(manifest['read_only_m1'] is True,'manifest_not_read_only_m1')
    limit=manifest.get('limit')
    if limit is not None:
        number(limit,integer=True);need(approved_partial,'unapproved_limit')
    totals={k:sum(v[k] for v in rows.values()) for k in COUNTERS}
    for key in COUNTERS[:8]:
        number(manifest['versions.'+key],integer=True)
        need(manifest['versions.'+key]==totals[key],'manifest_coverage_version_mismatch')
    mapping={'elements.before_dedup':'elements_before','elements.after_dedup':'elements_after',
             'bibtex.before_dedup':'bibtex_before','bibtex.after_dedup':'bibtex_after',
             'bibtex.deduplicated':'bibtex_duplicates','bibtex.unexportable':'bibtex_unexportable','bibtex.unresolved':'bibtex_unresolved',
             'quality.citations_unresolved':'citations_unresolved','quality.bibtex_conflicts':'bibtex_conflicts',
             'quality.bibtex_conflict_fields':'bibtex_conflict_fields','quality.bibtex_unexportable':'bibtex_unexportable','quality.bibtex_unresolved':'bibtex_unresolved'}
    for field,key in mapping.items():
        number(manifest[field],integer=True);need(manifest[field]==totals[key],'manifest_counter_mismatch')
    number(manifest['elements.deduplicated'],integer=True)
    need(manifest['elements.deduplicated']==totals['elements_before']-totals['elements_after'],'manifest_dedup_mismatch')
    need(table_counts['elements']==totals['elements_after'] and table_counts['bibtex']==totals['bibtex_after'],'coverage_output_mismatch')
    for name,count in table_counts.items():
        if 'validation.rows.'+name in manifest:
            number(manifest['validation.rows.'+name],integer=True)
            need(manifest['validation.rows.'+name]==count,'manifest_validation_rows_mismatch')
    return totals


def lineage(hashes, specs, pin_path):
    if pin_path is None:
        return {'status':'unavailable','same_downstream_snapshot':None,'qc':'unavailable','e2_e3_run_receipts':'unavailable'},None
    pins=strict_load(pin_path);need(pins['schema_version']==1,'unsupported_lineage_receipt')
    members=pins['member_m2_sha256'];matched=[];claimed=set()
    for spec in specs:
        expected_names={f'M2/{name}' for name in ('manifest.json','elements.parquet','hierarchy.parquet','bibtex.parquet')}
        choices=[m for m,p in members.items() if set(p)==expected_names and all(hashes[spec.key][name.removeprefix('M2/')]==h for name,h in p.items())]
        need(len(choices)==1,'downstream_lineage_mismatch')
        member=choices[0]
        need(spec.downstream_member in (None,member) and member not in claimed,'downstream_member_mismatch')
        claimed.add(member);matched.append({'range':spec.key,'status':'verified','binding':'exact_three_tables_and_manifest_sha256'})
    # This binds local per-member data to committed E3/E1 pins, not execution of E2/E3.
    return {'status':'verified','same_downstream_snapshot':True,'ranges':matched,'receipt_sha256':sha(pin_path),
            'release':pins['e1_release'],'qc':'unavailable','e2_e3_run_receipts':'unavailable'},receipt(pin_path)


def preflight(specs, *, frozen_confirmed=False, production=True, scratch_parent=None,
              downstream_pins=REPO/'config/matching-e3-corpus.json',
              compatible_policy_fingerprints=None, deep_audit=False, graph_nodes=200_000,
              sqlite_bytes=8*1024**3, batch_size=4096, m1_summary_receipt=None):
    need(frozen_confirmed is True,'operator_freeze_attestation_required')
    roots=check_specs(specs,production=production)
    need(deep_audit is False,'deep_audit_not_implemented_use_separate_budgeted_review')
    if scratch_parent is not None:
        scratch_parent=Path(scratch_parent).resolve()
        need(not any(scratch_parent.is_relative_to(r) for r in roots),'scratch_inside_frozen_input')
    free=shutil.disk_usage(scratch_parent or tempfile.gettempdir()).free
    need(free>=sqlite_bytes+64*1024**2,'insufficient_scratch_disk')
    pin_start=None if downstream_pins is None else (receipt(downstream_pins),sha(downstream_pins))
    started=time.perf_counter();before={};hashes={};parts={};dists={};manifests={};gaps={};private_missing={}; prepared={}
    for spec,root in zip(specs,roots):
        print(f'[M2] {spec.key}: receipts, stream manifest, hash, decode/join',flush=True)
        key=spec.key;before[key]={name:receipt(root/name) for name in FILES}
        for name in ('manifest.json','elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv'):
            need(before[key][name] is not None,'missing_required_'+name)
        manifest=stream_manifest(root/'manifest.json');manifests[key]=manifest
        from .common import SCHEMAS
        expected_schema=hashlib.sha256(''.join(str(s) for s in SCHEMAS.values()).encode()).hexdigest()
        need(manifest.get('fingerprints.schema')==expected_schema,'unsupported_schema_fingerprint')
        for field in ('software.python','software.pyarrow','software.parser'):
            version=manifest.get(field)
            need(version is None or (isinstance(version,str) and re.fullmatch(r'[A-Za-z0-9.+_-]{1,64}',version)), 'invalid_software_version')
        need(manifest.get('software.parser') in (None,manifest['parser_version']),'software_parser_version_mismatch')
        if 'fingerprints.config' in manifest:need(hexhash(manifest['fingerprints.config']),'invalid_config_fingerprint')
        need(hexhash(manifest.get('fingerprints.schema')) and hexhash(manifest.get('parser_policy.policy_fingerprint')),'missing_schema_policy_fingerprint')
        hashes[key]={name:sha(root/name) for name in FILES if before[key][name] is not None and name!='bibtex_audit.json'}
        rows,missing=coverage(root/'coverage.csv',spec.ids,approved_partial=spec.approved_partial)
        private_missing[key]=missing
        # Table SHA may be independently bound by downstream pins if historical manifest omitted it.
        bindings={}
        alternative={}
        if downstream_pins is not None:
            pin=strict_load(downstream_pins)
            for member,p in pin['member_m2_sha256'].items():
                if p.get('M2/manifest.json')==hashes[key]['manifest.json']:
                    alternative=p;break
        for name,output_key in [('elements.parquet','elements'),('hierarchy.parquet','hierarchy'),('bibtex.parquet','bibtex'),('coverage.csv','coverage.csv')]:
            expected=manifest.get('outputs.'+output_key+'.sha256')
            if expected is None and name!='coverage.csv':expected=alternative.get('M2/'+name)
            need(hexhash(expected),'unbound_core_file_'+name)
            need(hashes[key][name]==expected,'checksum_mismatch_'+name)
            bytes_expected=manifest.get('outputs.'+output_key+'.bytes')
            if bytes_expected is not None:
                number(bytes_expected,integer=True);need(bytes_expected==before[key][name]['bytes'],'bytes_mismatch_'+name)
            else:need(name!='coverage.csv' and alternative.get('M2/'+name)==expected,'missing_core_bytes_'+name)
            bindings[name]={'sha256':expected,'bytes':before[key][name]['bytes']}
        prepared[key]=(rows,missing,alternative)
        need(before[key]=={name:receipt(root/name) for name in FILES},'input_changed_during_metadata')
    policies={m['parser_policy.policy_fingerprint'] for m in manifests.values()}
    signatures={(m['parser_version'],m['fingerprints.schema'],m['parser_policy.include_partial']) for m in manifests.values()}
    need(len(signatures)==1,'incompatible_schema_or_partial_policy')
    if len(policies)>1:
        need(isinstance(compatible_policy_fingerprints,dict) and set(compatible_policy_fingerprints)==policies
             and all(isinstance(v,str) and v.strip() for v in compatible_policy_fingerprints.values()),'policy_variation_requires_scoped_review:'+json.dumps({k:m['parser_policy.policy_fingerprint'] for k,m in manifests.items()},sort_keys=True))
    downstream,pin_receipt=lineage(hashes,specs,downstream_pins)
    if downstream_pins is not None:
        need(pin_start==(receipt(downstream_pins),sha(downstream_pins)),'lineage_changed_during_preflight')
    for spec,root in zip(specs,roots):
        key=spec.key;manifest=manifests[key]
        rows,missing,alternative=prepared[key]
        need(before[key]=={name:receipt(root/name) for name in FILES},'metadata_result_stale')
        with tempfile.TemporaryDirectory(prefix='m2-report-',dir=scratch_parent) as work:
            metrics=scan_tables(root,rows,Path(work)/'joins.sqlite',batch_size=batch_size,graph_nodes=graph_nodes,sqlite_bytes=sqlite_bytes)
        for name,count in {**metrics['rows'],'coverage.csv':len(rows)}.items():
            declared=manifest.get('outputs.'+name+'.rows')
            if declared is not None:
                number(declared,integer=True);need(declared==count,'footer_or_coverage_row_mismatch')
            else:need(name!='coverage.csv' and alternative.get('M2/'+name+'.parquet') is not None,'unbound_core_row_count')
        totals=reconcile(manifest,rows,metrics['rows'],approved_partial=spec.approved_partial)
        expected_population=hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()
        need(manifest.get('fingerprints.input')==expected_population,'population_fingerprint_mismatch')
        numeric_fields=('timing.elapsed_seconds','timing.average_seconds_per_publication','memory.peak_rss_bytes','storage.output_bytes','storage.parts_bytes')
        for field in numeric_fields:
            if field in manifest:number(manifest[field],optional=True)
        distributions=metrics.pop('distributions')
        distributions['paper_seconds']=distribution(v['seconds'] for v in rows.values())
        distributions['observed_versions_per_processed_paper']=distribution(v['versions_total'] for v in rows.values())
        audit_status='not_present' if before[key]['bibtex_audit.json'] is None else 'not_checked'
        gaps[key]={'audit':audit_status,'audit_specific_metrics':None,'semantic_parsing_accuracy':None,'qc_120_cases':None,'version_key_membership':'unavailable'}
        performance={field.split('.')[1]:manifest.get(field) for field in numeric_fields}
        performance.update({'elapsed_scope':'single_invocation_including_resume','average_rss_bytes':None,
                            'per_paper_seconds_scope':'coverage_record_may_reuse_shard_time',
                            'complete_cpu_colab_benchmark':None,'disk_peak_bytes':None})
        actual={name:r['bytes'] if r else None for name,r in before[key].items()}
        parts[key]={'coverage':{'assigned_papers':len(spec.ids),'processed_papers':len(rows),'missing_coverage_papers':len(missing),
                       'papers_with_elements':sum(v['elements_after']>0 for v in rows.values()),'counters':totals,
                       'version_parse_rate':totals['versions_parsed']/totals['versions_total'] if totals['versions_total'] else None,
                       'unresolved_selected_papers':manifest['papers_total']-len(rows),
                       'read_only_m1':manifest.get('read_only_m1'),
                       'scope':'approved_partial' if spec.approved_partial or missing or manifest.get('limit') is not None else 'complete_assigned'},
                    'structure':metrics,'dedup':{'elements_before':totals['elements_before'],'elements_after':totals['elements_after'],
                       'element_savings_rate':(totals['elements_before']-totals['elements_after'])/totals['elements_before'] if totals['elements_before'] else None,
                       'bibtex_before':totals['bibtex_before'],'bibtex_after':totals['bibtex_after'],
                       'bibtex_duplicates':totals['bibtex_duplicates'],'bibtex_unexportable':totals['bibtex_unexportable'],
                       'bibtex_unresolved':totals['bibtex_unresolved']},
                    'performance':performance,'storage':{'present_bytes':actual,'declared_output_bytes':manifest.get('storage.output_bytes'),
                       'declared_parts_bytes':manifest.get('storage.parts_bytes'),'measured_parts_bytes':None,
                       'present_core_bytes':sum(actual[n] for n in ('elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv'))},
                    'evidence':gaps[key]}
        dists[key]=distributions
        for name in ('errors.json','checkpoint.json'):
            expected=manifest.get(f'outputs.{name}.sha256')
            if before[key][name] is None:status='not_present'
            elif expected is None:status='not_checked'
            else:
                need(hashes[key][name]==expected,'optional_receipt_mismatch');status='verified'
            gaps[key][name]=status
        need(before[key]=={name:receipt(root/name) for name in FILES},'input_changed_during_preflight')
    summary,distributions=combine(parts,dists)
    m1={'status':'unavailable','two_source_recovery_attribution':None}
    if m1_summary_receipt is not None:
        path,expected=m1_summary_receipt
        need(hexhash(expected) and sha(path)==expected,'m1_handoff_receipt_mismatch')
        m1_data=strict_load(path)
        m1={'status':'verified_aggregate_only','assigned_papers':m1_data['coverage']['assigned_papers'],
            'source_versions':m1_data['coverage']['source_versions_total'],'m2_observed_versions':summary['coverage']['counters']['versions_total'],
            'two_source_recovery_attribution':None,'note':'Unpaired aggregate cohorts do not prove cause of differences.'}
    import subprocess, platform, ijson, pyarrow
    code_sha=subprocess.check_output(['git','-C',str(REPO),'rev-parse','HEAD'],text=True).strip()
    code_dirty=bool(subprocess.check_output(['git','-C',str(REPO),'status','--porcelain'],text=True).strip())
    provenance={'code':{'commit':code_sha,'dirty':code_dirty,'module_sha256':{p.name:sha(p) for p in Path(__file__).parent.glob('*.py')}},
                'software':{'python':platform.python_version(),'pyarrow':pyarrow.__version__,'ijson':ijson.__version__,'ijson_backend':ijson.backend},
                'metric_dictionary_sha256':sha(REPO/'docs/m2-metric-dictionary.md'),'schema_version':1,'tool':'m2_report/1.0.0','production_assignments':production,
                'policy_compatibility':'operator_reviewed_compatible' if len(policies)>1 else 'identical_policy_fingerprints',
                'policy_review_scope':{k:m['parser_policy.policy_fingerprint'] for k,m in manifests.items()},
                'operator_attestation':True,'downstream_lineage':downstream,'m1_cohort_comparison':m1,
                'input_fingerprint_scope':'sorted_publication_ids_only_not_source_bytes',
                'ranges':{k:{'input_sha256':hashes[k],'manifest_schema':m['schema_version'],'parser_version':m['parser_version'],
                   'schema_fingerprint':m['fingerprints.schema'],'policy_fingerprint':m['parser_policy.policy_fingerprint'],
                   'declared_software':{field:m.get('software.'+field) for field in ('python','pyarrow','parser')},
                   'config_fingerprint':m.get('fingerprints.config'),'population_fingerprint':m.get('fingerprints.input'),
                   'include_partial':m['parser_policy.include_partial'],'core':'verified','audit':gaps[k]['audit']} for k,m in manifests.items()},
                'aggregator_observation':{'elapsed_seconds':time.perf_counter()-started,'process_rss_at_end_bytes':psutil.Process().memory_info().rss,
                     'scope':'report_aggregation_not_parser_benchmark'},
                'limitations':['Structural validation is not semantic accuracy.','Audit missing/present is not audit verification.',
                     'Historical manifests supported only by explicit schema 1/parser 1.0.0 adapter.',
                     'Root-only documents have no version edge attribution.','E2/E3 execution receipts and M2 QC are not supplied.',
                     'M1 two-source recovery is not synchronized or attributed without paired version evidence.']}
    private={'specs':[{'key':s.key,'root':str(r),'assigned_ids':sorted(s.ids),'approved_partial':s.approved_partial} for s,r in zip(specs,roots)],
             'receipts':before,'hashes':hashes,'missing_coverage_ids':private_missing,
             'downstream_pin_path':str(downstream_pins) if downstream_pins else None,'downstream_pin_receipt':pin_receipt,
             'downstream_pin_sha256':sha(downstream_pins) if downstream_pins else None,
             'm1_receipt':None if m1_summary_receipt is None else [str(m1_summary_receipt[0]),m1_summary_receipt[1]],
             'compatible_policy_review':{'rationales':compatible_policy_fingerprints,'ranges':{k:m['parser_policy.policy_fingerprint'] for k,m in manifests.items()}}}
    result = {'summary':summary,'distributions':distributions,'per_range':{k:{'summary':parts[k],'distributions':dists[k]} for k in parts},
            'provenance':provenance,'audit':private,'blockers':[]}
    from .publish import seal
    result['seal']=seal(result)
    return result


def combine(parts,dists):
    coverage_sum={k:sum(p['coverage'][k] for p in parts.values()) for k in ('assigned_papers','processed_papers','missing_coverage_papers','papers_with_elements')}
    totals={k:sum(p['coverage']['counters'][k] for p in parts.values()) for k in COUNTERS}
    coverage_sum.update({'scope':'approved_partial' if any(p['coverage']['scope']=='approved_partial' for p in parts.values()) else 'complete_assigned','counters':totals,'version_parse_rate':totals['versions_parsed']/totals['versions_total'] if totals['versions_total'] else None})
    rows={k:sum(p['structure']['rows'][k] for p in parts.values()) for k in ('elements','hierarchy','bibtex')}
    sum_map=lambda field:{k:sum(p['structure'][field].get(k,0) for p in parts.values()) for k in set().union(*(p['structure'][field] for p in parts.values()))}
    peaks=[p['performance']['peak_rss_bytes'] for p in parts.values()]
    # Missing one range stays unavailable rather than pretending a complete total.
    elapsed=[p['performance']['elapsed_seconds'] for p in parts.values()]
    summary={'coverage':coverage_sum,'rows':rows,
      'elements_by_kind':sum_map('elements_by_kind'),'papers_with_kind':sum_map('papers_with_kind'),
      'bibliography_fields_present':sum_map('bibliography_fields_present'),'entry_types':sum_map('entry_types'),
      'dedup':{'element_savings_rate':(totals['elements_before']-totals['elements_after'])/totals['elements_before'] if totals['elements_before'] else None,
               'bibtex_duplicates':totals['bibtex_duplicates'],'bibtex_unexportable':totals['bibtex_unexportable'],'bibtex_unresolved':totals['bibtex_unresolved']},
      'performance':{'observed_invocation_elapsed_sum_seconds':sum(elapsed) if all(x is not None for x in elapsed) else None,
          'observed_process_peak_rss_bytes':max((x for x in peaks if x is not None),default=None),
          'rss_ranges_measured':sum(x is not None for x in peaks),'mean_rss_bytes':None,'complete_end_to_end_seconds':None},
      'storage':{'present_core_bytes':sum(p['storage']['present_core_bytes'] for p in parts.values()),'full_final_tree_bytes':None,'disk_peak_bytes':None},
      'evidence':{'core':'verified','audit_specific_metrics':None,'m2_qc_accuracy':None,'version_key_membership':'unavailable'}}
    distributions={key:combine_histograms([d[key] for d in dists.values()]) for key in next(iter(dists.values()))}
    return summary,distributions
