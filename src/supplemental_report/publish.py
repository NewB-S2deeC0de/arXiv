"""Separate fourteen-file public handoff; private keyed evidence never leaves snapshot."""
import csv
import re
from pathlib import Path
import shutil
import tempfile
from m2_report.publish import atomic_new
from .common import REPO,child,number,need,privacy,privacy_json,safe_path,sha,strict_load,write_json,outside_inputs,scratch_directory
from .preflight import files_in_bundle, validate_result, frozen_roots


def public_paths(keys):
    need(len(keys)==4 and len(set(keys))==4 and all(isinstance(k,str) and re.fullmatch('[A-Za-z0-9_-]{1,128}',k) for k in keys),'four_public_ranges')
    return {'summary.json','metric_dictionary.md','provenance.json','m1_telemetry.json','m2_coverage.json','storage.json'} | {
        f'per_range/{key}/{name}.json' for key in keys for name in ('summary','m2_coverage')}


def safe_files(root,expected):
    # Bounded inventory for outputs: exact files and no symlink directories, including ancestors.
    root=safe_path(root)
    need(files_in_bundle(root,expected)==set(expected),'output_whitelist')
    for name in expected:
        path=root/name;safe_path(path);need(path.is_file(),'nonregular_output')


PUBLIC_KEYS = {
 'summary': {'schema_version','production','assigned_papers','m1_conclusion','m2_coverage_evidence','storage_state'},
 'provenance': {'schema_version','production','code','python','software','oracle_report_commit','m1_producer','m2_producer_commit','pins_sha256','consumed_input_sha256','m2_lineage','coverage','config_hash','freeze_attestation','aggregator_seconds','aggregator_scope','limitations','observed_at','evidence_seal'},
 'm1_telemetry': {'schema_version','evidence','baseline','availability','candidate_group','per_range','conclusion','api_wait_seconds','effective_crawler_seconds','mean_active_seconds_per_assigned_paper','caveat'},
 'm2_coverage': {'schema_version','evidence','scope','units','denominator','cohort','time_window','processed','counters','joint_histogram','observed_versions','parsed_versions','categories','positive_denominator_papers','macro_parsed_fraction','micro_parsed_fraction','paper_seconds','version_key_membership','caveat'},
 'range_summary': {'schema_version','range','m1_telemetry','storage','m2_coverage_evidence'},
}


def validate_public_object(name,obj):
    kind='range_summary' if name.startswith('per_range/') and name.endswith('/summary.json') else Path(name).stem
    if kind in PUBLIC_KEYS:need(set(obj)==PUBLIC_KEYS[kind],'unsupported_public_keys')
    if kind=='range_summary':need(obj['range']==Path(name).parts[1],'public_range_identity')
    if kind=='summary':
        number(obj['assigned_papers'],integer=True)
        need(type(obj['production']) is bool,'invalid_production_flag')
    if kind=='m2_coverage':
        for field in ('processed','denominator','positive_denominator_papers'):number(obj[field],integer=True)
        for mapping in ('counters','categories'):
            for value in obj[mapping].values():number(value,integer=True)
        need(sum(obj['categories'].values())==obj['processed'],'public_category_partition')
        need(sum(row[2] for row in obj['joint_histogram'])==obj['processed'],'public_joint_partition')
        for row in obj['joint_histogram']:
            need(len(row)==3,'invalid_joint_row')
            for value in row:number(value,integer=True)
            need(row[1]<=row[0] and row[2]>0,'invalid_joint_counts')
    if kind=='storage':
        need(set(obj)<= {'schema_version','state','covered_ranges','complete_logical_bytes','per_range','scope','historical_peak_bytes','observation','observed_bytes_lower_bound','historical_frozen','current_categories','direct_parsed_present_bytes','direct_stat_drift_bytes'},'unsupported_storage_keys')
        need(obj['state'] in ('complete','partial','unavailable'),'storage_state')
        if obj['state']!='complete':need(obj['complete_logical_bytes'] is None,'partial_complete_total')

def supplemental_privacy(obj):
    if isinstance(obj,dict):
        for key,value in obj.items():
            need(key.lower().replace('-','_') not in ('token','secret','password','api_key','access_token','authorization','arxiv_id','citation_key','paper_id'),'private_public_field')
            supplemental_privacy(key);supplemental_privacy(value)
    elif isinstance(obj,list):
        for value in obj:supplemental_privacy(value)
    elif isinstance(obj,str):
        need(re.search(r'\b[a-z][a-z.-]*/[0-9]{7}(?:v[0-9]+)?\b',obj) is None,'private_legacy_identifier')


def public_validate(root,names,*,max_bytes=10_000_000):
    need(sum((Path(root)/n).stat().st_size for n in names)<=max_bytes,'public_size_budget')
    for name in names:
        path=Path(root)/name
        if name.endswith('.json'):
            obj=strict_load(path,max_bytes=max_bytes)
            need(isinstance(obj,dict) and obj.get('schema_version')==1 and type(obj['schema_version']) is int,'public_schema')
            privacy_json(obj)
            supplemental_privacy(obj)
            validate_public_object(name,obj)
        else:privacy(path.read_text(encoding='utf8'))


def verify_snapshot(root):
    root=safe_path(root);marker=strict_load(root/'complete.json')
    need(marker.get('schema_version')==1 and marker.get('complete') is True,'incomplete_snapshot')
    names=public_paths(marker['ranges']);expected=names|{'audit.json','publications.csv'}
    need(set(marker['checksums'])==expected,'snapshot_manifest_whitelist')
    safe_files(root,expected|{'complete.json'})
    for name,h in marker['checksums'].items():need(sha(root/name)==h,'snapshot_checksum_mismatch')
    public_validate(root,names)
    return marker


def check_destination(destination,result,*,snapshot=None):
    roots=list(frozen_roots(result))
    if snapshot is not None:roots.append(safe_path(snapshot))
    path=outside_inputs(destination,roots)
    need(not path.exists(),'output_already_exists')
    return path


def publish(result,destination,*,config_hash,allow_partial=False):
    validate_result(result,config_hash);need(not result['blockers'],'preflight_blocked')
    need(result['storage']['state']=='complete' or (allow_partial is True and result['storage']['state']=='partial'),'storage_review_required')
    destination=check_destination(destination,result)
    need(check_destination(destination,result)==destination,'destination_changed')
    destination.parent.mkdir(parents=True,exist_ok=True)
    keys=sorted(result['per_range']);names=public_paths(keys)
    with scratch_directory(destination.parent,frozen_roots(result),prefix='.supplemental-staging-') as tmp:
        staged=Path(tmp)/'snapshot';staged.mkdir()
        for name in ('summary','provenance','m1_telemetry','m2_coverage','storage'):write_json(staged/(name+'.json'),result[name])
        shutil.copyfile(REPO/'docs/supplemental-metric-dictionary.md',staged/'metric_dictionary.md')
        for key,part in result['per_range'].items():
            target=staged/'per_range'/key;target.mkdir(parents=True)
            write_json(target/'summary.json',{'schema_version':1,'range':key,'m1_telemetry':part['m1_telemetry'],'storage':result['storage']['per_range'].get(key,{'state':'unavailable'}),'m2_coverage_evidence':'verified_frozen'})
            write_json(target/'m2_coverage.json',part['m2_coverage'])
        write_json(staged/'audit.json',result['private'])
        fields=['arxiv_id','range_key','versions_total','versions_parsed','versions_empty','versions_partial','versions_pending','versions_failed','missing','gather_failed','parsed_fraction','seconds']
        with (staged/'publications.csv').open('w',newline='',encoding='utf8') as stream:
            writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
            for key,rows in sorted(result['private']['rows'].items()):
                for paper,r in sorted(rows.items()):
                    values={k:r[k] for k in fields if k in r}
                    writer.writerow({'arxiv_id':paper,'range_key':key,**values,'parsed_fraction':r['versions_parsed']/r['versions_total'] if r['versions_total'] else ''})
        public_validate(staged,names)
        checksums={n:sha(staged/n) for n in sorted(names|{'audit.json','publications.csv'})}
        validate_result(result,config_hash)
        need(check_destination(destination,result)==destination,'destination_changed')
        atomic_new(staged,destination)
        try:
            for n,h in checksums.items():need(sha(destination/n)==h,'final_destination_readback')
            validate_result(result,config_hash)
            write_json(destination/'complete.json',{'schema_version':1,'complete':True,'ranges':keys,'checksums':checksums})
            verify_snapshot(destination)
        except BaseException:
            shutil.rmtree(destination)  # Reserved exclusively by atomic_new in this invocation.
            raise
    return destination


def handoff(snapshot,destination,*,max_bytes=10_000_000):
    snapshot=safe_path(snapshot);marker=verify_snapshot(snapshot);names=public_paths(marker['ranges'])
    audit=strict_load(snapshot/'audit.json',max_bytes=64*1024**2)
    dummy={'private':audit};destination=check_destination(destination,dummy,snapshot=snapshot)
    need(not destination.is_relative_to(snapshot) and not snapshot.is_relative_to(destination),'handoff_overlaps_snapshot')
    public_validate(snapshot,names,max_bytes=max_bytes)
    need(check_destination(destination,dummy,snapshot=snapshot)==destination,'destination_changed')
    destination.parent.mkdir(parents=True,exist_ok=True)
    roots=(*frozen_roots(dummy),snapshot)
    with scratch_directory(destination.parent,roots,prefix='.supplemental-handoff-') as tmp:
        staged=Path(tmp)/'public';staged.mkdir()
        for name in sorted(names):
            need(sha(snapshot/name)==marker['checksums'][name],'snapshot_changed_during_handoff')
            target=staged/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(snapshot/name,target)
            need(sha(target)==marker['checksums'][name],'staged_handoff_readback')
        need(check_destination(destination,dummy,snapshot=snapshot)==destination,'destination_changed')
        atomic_new(staged,destination)
        try:
            safe_files(destination,names)
            for name in names:need(sha(destination/name)==marker['checksums'][name],'handoff_final_readback')
            public_validate(destination,names,max_bytes=max_bytes)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return destination
