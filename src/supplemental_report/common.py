"""Shared reviewed M2 primitives plus bounded supplemental input contracts."""
from __future__ import annotations
import csv
from contextlib import contextmanager
import tempfile
import importlib.metadata
import platform
import sqlite3
import sys
import pyarrow
import hashlib
import json
import math
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from m2_report.common import ReportError, need, number, sha, receipt, strict_load, write_json, privacy_json, privacy

REPO = Path(__file__).resolve().parents[2]
PINS = REPO/'config/supplemental-metrics-pins.json'
PINS_SHA = 'f1a4949a9834cb1bdfaf0621c4c289815a0b1bf05d247275ebbe3301aea111b1'


def digest(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()).hexdigest()


def utc(): return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    need(isinstance(value,str),'invalid_utc')
    try: result=datetime.fromisoformat(value.replace('Z','+00:00'))
    except ValueError as exc: raise ReportError('invalid_utc') from exc
    need(result.tzinfo is not None and result.utcoffset().total_seconds()==0,'non_utc_timestamp')
    return result


def safe_path(path, *, allow_top_link=False, required=True):
    path=Path(path).absolute()
    for ancestor in list(reversed(path.parents))+[path]:
        need(not ancestor.is_symlink() or (allow_top_link and ancestor==path),'linked_input_path')
    if required: need(path.exists(),'missing_required_path')
    return path.resolve(strict=required)


def normalized_roots(roots):
    return tuple(safe_path(root,required=False) for root in roots if root is not None)


def outside_inputs(path, roots, *, scratch_parent=False):
    """Resolve before comparing; ancestors allowed only for a scratch parent."""
    path=safe_path(path,required=False)
    for root in normalized_roots(roots):
        need(not path.is_relative_to(root) and (scratch_parent or not root.is_relative_to(path)),
             'scratch_inside_input' if scratch_parent else 'output_overlaps_input')
    return path


@contextmanager
def scratch_directory(parent, roots, *, prefix):
    parent=outside_inputs(parent,roots,scratch_parent=True)
    need(parent.is_dir(),'scratch_parent_missing')
    # Recheck immediately before reserving, then validate the actual exclusive child.
    need(outside_inputs(parent,roots,scratch_parent=True)==parent,'scratch_parent_changed')
    with tempfile.TemporaryDirectory(prefix=prefix,dir=parent) as name:
        child=outside_inputs(name,roots)
        yield child


def child(root, *parts, required=True):
    need(all(isinstance(p,str) and p not in ('','.', '..') and '/' not in p and '\\' not in p for p in parts),'unsafe_child')
    path=Path(root).joinpath(*parts)
    safe_path(path,required=required)
    need(path.resolve().is_relative_to(Path(root).resolve()),'path_escape')
    return path


def load_pins(path=PINS, *, production=True):
    if production: need(Path(path).resolve()==PINS.resolve() and sha(path)==PINS_SHA,'unreviewed_production_pins')
    obj=strict_load(safe_path(path),max_bytes=200_000)
    need(obj.get('schema_version')==1,'unsupported_pins')
    return obj


def code_binding():
    paths=list((REPO/'src/supplemental_report').glob('*.py'))
    paths += [REPO/'src/m2_report'/n for n in ('__init__.py','common.py','metrics.py','publish.py')]
    paths += [PINS,REPO/'docs/supplemental-metric-dictionary.md',REPO/'requirements-supplemental-report.txt']
    return {str(p.relative_to(REPO)):sha(p) for p in paths}


def git_info():
    def git(*args):return subprocess.check_output(['git','-C',str(REPO),*args],text=True).strip()
    return {'commit':git('rev-parse','HEAD'),'dirty':bool(git('status','--porcelain')),'module_hashes':code_binding()}


def bootstrap(root, expected_sha):
    need(re.fullmatch('[0-9a-f]{40}',expected_sha or '') is not None,'exact_reviewed_sha_required')
    root=safe_path(root)
    def git(*args):return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()
    need(git('remote','get-url','origin')=='https://github.com/NewB-S2deeC0de/arXiv.git','wrong_code_remote')
    need(git('rev-parse','HEAD')==expected_sha,'wrong_code_revision')
    need(not git('status','--porcelain'),'dirty_code_checkout')
    need((root/'src/supplemental_report/preflight.py').is_file(),'missing_supplemental_module')
    return {'commit':expected_sha,'dirty':False}


class Inputs:
    """Only small consumed telemetry/CSV/handoff files; never source or Parquet."""
    def __init__(self, *, max_bytes=256*1024**2, total_bytes=1024**3, max_rows=2_000_000, line_bytes=1024**2):
        self.limits=dict(max_bytes=max_bytes,total_bytes=total_bytes,max_rows=max_rows,line_bytes=line_bytes)
        need(all(type(v) is int and v>0 for v in self.limits.values()),'invalid_input_budget')
        self.files={};self.total=0

    def track(self,path,expected=None,optional=False,large_hash_only=False):
        path=safe_path(path,required=not optional);key=str(path)
        before=receipt(path)
        if before is None:
            self.files[key]={'receipt':None,'sha256':None};return False
        need(before['bytes']<=(1024**3 if large_hash_only else self.limits['max_bytes']),'input_byte_budget')
        if key not in self.files:self.total+=before['bytes']
        need(self.total<=self.limits['total_bytes'],'total_input_byte_budget')
        actual=sha(path)
        need(expected is None or actual==expected,'input_checksum_mismatch')
        need(receipt(path)==before,'input_changed_during_hash')
        new={'receipt':before,'sha256':actual}
        need(key not in self.files or self.files[key]==new,'input_changed_during_read')
        self.files[key]=new
        return True

    def json(self,path,expected=None,optional=False):
        if not self.track(path,expected,optional):return None
        return strict_load(path,max_bytes=min(self.limits['max_bytes'],16*1024**2))

    def csv(self,path,fields):
        self.track(path)
        with Path(path).open(encoding='utf8',newline='') as stream:
            def lines():
                i=0
                while True:
                    line=stream.readline(self.limits['line_bytes']+1)
                    if not line:break
                    need(len(line.encode('utf8'))<=self.limits['line_bytes'],'input_line_budget')
                    need(i<=self.limits['max_rows'],'input_row_budget');i+=1
                    yield line
            rows=csv.DictReader(lines())
            need(rows.fieldnames==list(fields),'unsupported_csv_header')
            for i,row in enumerate(rows):
                need(i<self.limits['max_rows'] and None not in row and all(v is not None for v in row.values()),'malformed_csv')
                yield row
        self.track(path)

    def verify(self): verify_inputs(self.files)


def verify_inputs(files):
    for name,expected in files.items():
        path=safe_path(name,required=expected['receipt'] is not None)
        need(receipt(path)==expected['receipt'],'stale_input_receipt')
        if expected['receipt'] is not None:
            need(sha(path)==expected['sha256'],'stale_input_hash')
            need(receipt(path)==expected['receipt'],'input_changed_during_recheck')


def close(a,b):
    need((a is None and b is None) or (type(a) in (int,float) and type(b) in (int,float) and math.isclose(a,b,rel_tol=1e-10,abs_tol=1e-7)),'frozen_aggregate_mismatch')


def metric(value,unit,scope,evidence,denominator=None,caveat=''):
    return {'value':value,'unit':unit,'scope':scope,'cohort':scope,'time_window':'existing_frozen_sessions' if evidence=='verified_frozen' else 'current_observation',
            'evidence':evidence,'denominator':denominator,'caveat':caveat}


def runtime_dependencies():
    return {'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,
            'pyarrow_installed':importlib.metadata.version('pyarrow'),'pyarrow_imported':pyarrow.__version__}


# Capture source bytes before any subsequent phase can import changed files.
IMPORTED_BINDING=code_binding()
IMPORTED_DEPENDENCIES=runtime_dependencies()
IMPORTED_REVISION=subprocess.check_output(['git','-C',str(REPO),'rev-parse','HEAD'],text=True).strip()


def execution_identity(expected_revision):
    need(isinstance(expected_revision,str) and re.fullmatch('[0-9a-f]{40}',expected_revision) is not None,'exact_reviewed_sha_required')
    info=git_info()
    need(info['commit']==expected_revision,'wrong_execution_revision')
    need(info['commit']==IMPORTED_REVISION,'imported_revision_changed_restart')
    need(info['dirty'] is False,'dirty_code_checkout')
    need(info['module_hashes']==IMPORTED_BINDING,'imported_source_changed_restart')
    dependencies=runtime_dependencies()
    need(dependencies==IMPORTED_DEPENDENCIES and dependencies['pyarrow_installed']==dependencies['pyarrow_imported']=='23.0.1','execution_dependency_changed_restart')
    for name,module in list(sys.modules.items()):
        if name.split('.')[0] in ('supplemental_report','m2_report') and getattr(module,'__file__',None):
            need(Path(module.__file__).resolve().is_relative_to(REPO/'src'),'imported_module_outside_checkout')
    return {'expected_revision':expected_revision,'code':info,'dependencies':dependencies}
