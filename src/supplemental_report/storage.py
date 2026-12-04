"""Bounded, metadata-only DFS. SQLite bounds directory-identity memory."""
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import math
import shutil
import re
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
from .common import digest, need, receipt, safe_path, utc


@dataclass(frozen=True)
class Budgets:
    max_files:int=5_000_000
    max_dirs:int=1_000_000
    max_depth:int=64
    max_entries_per_dir:int=100_000
    max_seconds:float=3600
    scratch_bytes:int=512*1024**2

    def __post_init__(self):
        for key,value in asdict(self).items():
            if key=='max_seconds':need(type(value) in (int,float) and math.isfinite(value) and value>0,'invalid_storage_budget')
            else:need(type(value) is int and value>0,'invalid_storage_budget')


def classify(parts,recovery=False):
    first=parts[0]
    prefix='recovery' if recovery else 'canonical'
    if first=='parsed':
        if recovery:return 'recovery_other','other'
        name=parts[1] if len(parts)>1 else ''
        category='core' if name in ('elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv') else 'metadata' if name in ('manifest.json','errors.json','checkpoint.json') else 'audit' if name=='bibtex_audit.json' else 'parts' if name=='_parts' else 'other'
        return 'm2_'+category,category
    category='corpus' if first=='data' else first if first in ('logs','metrics','progress','exports') else 'other'
    subtype='other'
    if first=='data':
        version_stage=parts[4] if len(parts)>=6 and parts[2]=='versions' and re.fullmatch(r'v[1-9][0-9]*',parts[3]) else None
        paper_stage=parts[2] if len(parts)>=4 and parts[2] in ('discovery','metadata','references') else None
        if version_stage=='source' and parts[5]=='tex' and Path(parts[-1]).suffix.lower() in ('.tex','.bib'):
            subtype='retained_'+Path(parts[-1]).suffix.lower()[1:]
        elif (version_stage or paper_stage) in ('metadata','discovery'):subtype='metadata'
        elif (version_stage or paper_stage)=='references':subtype='references'
        elif parts[-1] in ('complete.json','verification.json','inventory.json','response.json'):subtype='markers'
        elif version_stage=='source' and parts[-1].endswith(('.tar','.tar.gz','.gz','.zip')):subtype='retained_archive'
    return prefix+'_'+category,subtype


def scan_tree(root,ids,*,config_hash,budgets=Budgets(),scratch_parent=None,recovery=False,progress=print,selected_export_id=None):
    root=safe_path(root,required=False)
    scratch_parent=safe_path(scratch_parent or tempfile.gettempdir())
    need(not scratch_parent.is_relative_to(root),'scratch_inside_input')
    need(shutil.disk_usage(scratch_parent).free>=budgets.scratch_bytes,'insufficient_scratch')
    started=utc();start=time.monotonic();categories={};errors=Counter();subtypes=Counter();digest_state_value=[0]
    counts={'files':0,'directories':0,'hardlinked_paths':0,'unknown_paper_folders':0};present=set();selected_exports={};direct=Counter();fatal=False
    if not root.exists():return {'state':'not_present','complete_logical_bytes':None,'observed_bytes_lower_bound':0,'config_hash':config_hash,'root_receipt':None,'started_at':started,'finished_at':utc(),'categories':{}}
    need(root.is_dir(),'storage_root_not_directory')
    before=receipt_dir(root)
    def error(code):
        nonlocal fatal
        errors[code]+=1;fatal=True
    direct_status={}
    if not recovery:
        for name in ('elements.parquet','hierarchy.parquet','bibtex.parquet','coverage.csv','manifest.json','errors.json','checkpoint.json','bibtex_audit.json','_parts'):
            path=root/'parsed'/name
            try:
                s=path.lstat()
                direct_status[name]={'state':'complete','evidence':'verified_current_metadata','content_verified':False,'scope':'direct_entry_stat_only','logical_bytes':s.st_size if stat.S_ISREG(s.st_mode) else None}
            except FileNotFoundError:direct_status[name]={'state':'not_present','logical_bytes':None}
            except OSError as exc:direct_status[name]={'state':'unavailable','logical_bytes':None};error(type(exc).__name__)

    stack=[]
    with tempfile.TemporaryDirectory(prefix='supplemental-stat-',dir=scratch_parent) as tmp:
        db=sqlite3.connect(str(Path(tmp)/'dirs.sqlite'));db.execute('PRAGMA cache_size=-1024');db.execute('CREATE TABLE dirs (dev TEXT, ino TEXT, PRIMARY KEY(dev,ino))')
        def enter(path,relative,depth):
            if depth>budgets.max_depth: error('depth_budget');return
            try:
                s=path.stat(follow_symlinks=False)
                if not stat.S_ISDIR(s.st_mode):error('directory_changed_or_linked');return
                db.execute('INSERT INTO dirs VALUES (?,?)',(str(s.st_dev),str(s.st_ino)));db.commit()
                if (Path(tmp)/'dirs.sqlite').stat().st_size>budgets.scratch_bytes:error('scratch_budget');return
                it=os.scandir(path);stack.append([path,relative,depth,it,0,(s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino)])
                counts['directories']+=1
                if counts['directories']%1000==0:progress(f'[storage] directories={counts["directories"]} files={counts["files"]}')
                record=json.dumps([relative,'directory',s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino],separators=(',',':')).encode()
                digest_state_value[0]=(digest_state_value[0]+int.from_bytes(hashlib.sha256(record).digest(),'big'))%(1<<256)
            except sqlite3.IntegrityError:error('directory_alias')
            except OSError as exc:error(type(exc).__name__)
        enter(root,(),0)
        try:
            while stack:
                if counts['files']>=budgets.max_files or counts['directories']>budgets.max_dirs or time.monotonic()-start>budgets.max_seconds:
                    error('traversal_budget');break
                frame=stack[-1];path,relative,depth,it,entries,initial=frame
                try:entry=next(it)
                except StopIteration:
                    it.close();stack.pop()
                    try:
                        s=path.stat(follow_symlinks=False)
                        if (s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino)!=initial:error('directory_changed')
                    except OSError as exc:error(type(exc).__name__)
                    continue
                except OSError as exc:error(type(exc).__name__);it.close();stack.pop();continue
                frame[4]+=1
                if frame[4]>budgets.max_entries_per_dir:error('directory_entry_budget');break
                rel=relative+(entry.name,)
                try:
                    s=entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(s.st_mode):error('nested_symlink');continue
                    if stat.S_ISDIR(s.st_mode):
                        if len(rel)==2 and rel[0]=='data':
                            if rel[1] in ids:present.add(rel[1])
                            else:counts['unknown_paper_folders']+=1
                        enter(Path(entry.path),rel,depth+1);continue
                    if not stat.S_ISREG(s.st_mode):error('nonregular_file');continue
                    again=(path/entry.name).stat(follow_symlinks=False)
                    if (s.st_mode,s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino)!=(again.st_mode,again.st_size,again.st_mtime_ns,again.st_dev,again.st_ino):error('file_changed');continue
                    category,subtype=classify(rel,recovery)
                    item=categories.setdefault(category,{'bytes':0,'files':0});item['bytes']+=s.st_size;item['files']+=1
                    subtypes[subtype]+=s.st_size;counts['files']+=1;counts['hardlinked_paths']+=int(s.st_nlink>1)
                    if rel[0]=='exports' and len(rel)>2 and rel[1]==selected_export_id:selected_exports[rel[1]]=selected_exports.get(rel[1],0)+s.st_size
                    if rel[0]=='parsed' and len(rel)==2:direct[category]+=s.st_size
                    # Order independent digest: sum SHA256 stat records modulo 2**256 below.
                    record=json.dumps([rel,s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino],separators=(',',':')).encode()
                    stat_hash=int.from_bytes(hashlib.sha256(record).digest(),'big')
                    digest_state_value[0]=(digest_state_value[0]+stat_hash)%(1<<256)
                    if counts['files']%1000==0:progress(f'[storage] files={counts["files"]} categories={len(categories)}')
                except OSError as exc:error(type(exc).__name__)
        finally:
            for frame in stack:frame[3].close()
            db.close()
    prefix='recovery' if recovery else 'canonical'
    for category in ('corpus','logs','metrics','progress','exports','other'):
        categories.setdefault(prefix+'_'+category,{'bytes':0,'files':0})
    if not recovery:
        for category in ('core','metadata','audit','parts','other'):categories.setdefault('m2_'+category,{'bytes':0,'files':0})
    total=sum(c['bytes'] for c in categories.values())
    state='partial' if fatal else 'complete'
    progress(f'[storage] finished files={counts["files"]} directories={counts["directories"]} state={state}')
    return {'state':state,'evidence':'observed_partial' if fatal else 'verified_current_metadata','config_hash':config_hash,
            'complete_logical_bytes':None if fatal else total,'observed_bytes_lower_bound':total,'counts':counts,
            'categories':{k:{'state':state,'complete_logical_bytes':None if fatal else v['bytes'],'observed_bytes_lower_bound':v['bytes'],'files':v['files']} for k,v in sorted(categories.items())},
            'subtype_bytes':dict(subtypes),'direct_parsed_bytes':dict(direct),'direct_parsed_status':direct_status,'export_subtotals_nonadditive':selected_exports,
            'assigned_folders_present':len(present),'assigned_folders_missing':None if fatal else len(ids)-len(present),
            'errors':dict(errors),'stat_digest':f'{digest_state_value[0]:064x}','root_receipt':before,
            'started_at':started,'finished_at':utc(),'classification_version':1,'budgets':asdict(budgets),
            'units':'logical_bytes_per_regular_path','denominator':'observed_regular_file_paths','cohort':'selected_root_only','scope':'recovery_tree_separate' if recovery else 'canonical_m1_plus_separate_parsed_categories',
            'aggregator_scan_seconds':time.monotonic()-start,'aggregator_scope':'metadata_inventory_not_producer_time','observation':'one_pass_with_operator_attestation_not_cryptographic_tree_freeze','unique_physical_bytes':None,
            'caveat':'Logical bytes per regular path, not quota, allocated blocks, historical final size or peak. Category completeness conservative after any traversal error.'}


def receipt_dir(path):
    s=Path(path).stat();return {'bytes':s.st_size,'mtime_ns':s.st_mtime_ns,'device':s.st_dev,'inode':s.st_ino}


def selected_export_stat(root):
    """Bounded direct stat subtotal; frozen schema-3 export is flat, no payload reads."""
    root=safe_path(root);total=files=0;errors=Counter()
    with os.scandir(root) as entries:
        for i,entry in enumerate(entries):
            if i>=128:errors['entry_budget']+=1;break
            try:
                s=entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(s.st_mode):errors['unexpected_export_entry']+=1;continue
                total+=s.st_size;files+=1
            except OSError as exc:errors[type(exc).__name__]+=1
    return {'state':'partial' if errors else 'complete','evidence':'observed_partial' if errors else 'verified_current_metadata',
            'complete_logical_bytes':None if errors else total,'observed_bytes_lower_bound':total,'files':files,
            'scope':'selected_frozen_export_nonadditive','errors':dict(errors),'observed_at':utc()}


def historical_storage_summary(pinned):
    """Declared historical bytes are inherited evidence, never a live measurement."""
    result={**pinned};parts=pinned.get('m2_per_range',{})
    fields={}
    for name in ('declared_output_bytes','declared_parts_bytes'):
        values=[part.get(name) for part in parts.values()]
        available=len(values)==4 and all(type(v) is int and v>=0 for v in values)
        fields[name]=sum(values) if available else None
    result['m2_group_declared']={**fields,'scope':'frozen_manifest_declarations_not_present_tree_or_peak',
                                 'evidence':'verified_frozen' if all(v is not None for v in fields.values()) else 'unavailable'}
    return result
