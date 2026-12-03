"""New-directory-only snapshots and strict, small public handoffs."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from .common import FILES, ReportError, need, privacy_file, receipt, sha, strict_load, write_json


def public_paths(keys):
    return {'summary.json','distributions.json','metric_dictionary.md','provenance.json'} | {
        f'per_range/{key}/{name}.json' for key in keys for name in ('summary','distributions')}


def seal(result):
    payload={k:v for k,v in result.items() if k!='seal'}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def unchanged(result):
    need(result['seal']==seal(result),'stale_or_edited_preflight_result')
    need(all(sha(Path(__file__).parent/name)==expected for name,expected in result['provenance']['code']['module_sha256'].items()),'report_code_changed_after_preflight')
    audit=result['audit']
    for spec in audit['specs']:
        root=Path(spec['root']);key=spec['key']
        need(audit['receipts'][key]=={n:receipt(root/n) for n in FILES},'stale_input_receipt')
        for name,expected in audit['hashes'][key].items():
            need(sha(root/name)==expected,'input_hash_changed_after_preflight')
        need(audit['receipts'][key]=={n:receipt(root/n) for n in FILES},'input_changed_during_publish_hash')
    if audit['downstream_pin_path']:
        p=Path(audit['downstream_pin_path'])
        need(receipt(p)==audit['downstream_pin_receipt'] and sha(p)==audit['downstream_pin_sha256'],'lineage_receipt_changed')
    if audit['m1_receipt']:
        path,expected=audit['m1_receipt'];need(sha(path)==expected,'m1_receipt_changed')


def verify_snapshot(root):
    root=Path(root);need(not root.is_symlink(),'snapshot_symlink')
    marker=strict_load(root/'complete.json');need(marker['schema_version']==1,'complete_schema')
    keys=marker['ranges'];need(len(keys)==4 and len(set(keys))==4,'snapshot_ranges')
    need(set(marker['checksums'])==public_paths(keys)|{'audit.json'},'snapshot_whitelist')
    for name,expected in marker['checksums'].items():
        path=root/name
        need(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink(),'snapshot_unsafe_path')
        need(sha(path)==expected,'snapshot_checksum_mismatch')
    need({p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}==set(marker['checksums'])|{'complete.json'},'snapshot_extra_files')
    return marker


def atomic_new(staged, destination):
    # Reserve exclusively; rename can replace only this newly owned empty directory.
    destination.mkdir(exist_ok=False)
    try:
        try:
            staged.rename(destination)
        except OSError:
            # Drive FUSE may reject replacement of an exclusively reserved directory.
            for source in sorted(staged.rglob('*'), key=lambda p: (p.name == 'complete.json', str(p))):
                target = destination/source.relative_to(staged)
                if source.is_dir(): target.mkdir(exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
        for source in staged.rglob('*') if staged.exists() else ():
            if source.is_file(): need(sha(source)==sha(destination/source.relative_to(staged)), 'promotion_readback_mismatch')
    except BaseException:
        shutil.rmtree(destination)  # Exclusively created by this invocation.
        raise


def publish(result, destination):
    need(not result['blockers'],'preflight_blocked')
    unchanged(result)
    destination=Path(destination).resolve()
    need(not destination.exists(),'output_already_exists')
    for spec in result['audit']['specs']:
        need(not destination.is_relative_to(Path(spec['root'])) and not Path(spec['root']).is_relative_to(destination),'output_overlaps_input')
    destination.parent.mkdir(parents=True,exist_ok=True)
    dictionary=Path(__file__).resolve().parents[2]/'docs/m2-metric-dictionary.md'
    need(sha(dictionary)==result['provenance']['metric_dictionary_sha256'],'metric_dictionary_changed')
    with tempfile.TemporaryDirectory(prefix='.m2-report-staging-',dir=destination.parent) as tmp:
        staged=Path(tmp)/'snapshot';staged.mkdir()
        for name in ('summary','distributions','provenance','audit'):write_json(staged/f'{name}.json',result[name])
        shutil.copyfile(dictionary,staged/'metric_dictionary.md')
        for key,values in result['per_range'].items():
            target=staged/'per_range'/key;target.mkdir(parents=True)
            for name,obj in values.items():write_json(target/f'{name}.json',obj)
        expected=public_paths(result['per_range'])|{'audit.json'}
        for name in expected-{'audit.json'}:privacy_file(staged/name)
        checksums={name:sha(staged/name) for name in sorted(expected)}
        # Recheck content after writing staged outputs, before the success marker/rename.
        unchanged(result)
        write_json(staged/'complete.json',{'schema_version':1,'ranges':sorted(result['per_range']),'checksums':checksums})
        verify_snapshot(staged)
        need(not destination.exists(),'output_race')
        atomic_new(staged,destination)
        try:
            verify_snapshot(destination)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return destination


def handoff(snapshot,destination,*,max_bytes=10_000_000):
    snapshot=Path(snapshot).resolve();marker=verify_snapshot(snapshot)
    destination=Path(destination).resolve();need(not destination.exists(),'handoff_already_exists')
    need(not destination.is_relative_to(snapshot) and not snapshot.is_relative_to(destination),'handoff_overlaps_snapshot')
    audit=strict_load(snapshot/'audit.json')
    for spec in audit['specs']:
        root=Path(spec['root']).resolve()
        need(not destination.is_relative_to(root) and not root.is_relative_to(destination),'handoff_overlaps_frozen_input')
    names=public_paths(marker['ranges'])
    need(sum((snapshot/name).stat().st_size for name in names)<=max_bytes,'handoff_size_budget')
    # Never rebaseline an expectation from a copy: use the verified complete marker.
    destination.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.m2-handoff-',dir=destination.parent) as tmp:
        staged=Path(tmp)/'public';staged.mkdir()
        for name in sorted(names):
            need(sha(snapshot/name)==marker['checksums'][name],'snapshot_changed_during_handoff')
            privacy_file(snapshot/name)
            target=staged/name;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(snapshot/name,target)
            need(sha(target)==marker['checksums'][name],'handoff_readback_mismatch')
        need(not destination.exists(),'handoff_output_race')
        atomic_new(staged,destination)
        try:
            for name in names:
                need(sha(destination/name)==marker['checksums'][name], 'handoff_final_readback_mismatch')
        except BaseException:
            shutil.rmtree(destination)
            raise
    return destination
