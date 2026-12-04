"""Tiny explicit synthetic Drive smoke; never reads existing production artifacts."""
from pathlib import Path
import tempfile
import uuid
from .common import REPO,need,safe_path,outside_inputs,scratch_directory
from .preflight import preflight,scan_storage
from .publish import publish,handoff,verify_snapshot,public_paths
from .synthetic import make_fixture


def run_smoke(parent,*,forbidden_roots,scratch_parent='/tmp'):
    need(forbidden_roots,'explicit_frozen_roots_required')
    forbidden_roots=(*forbidden_roots,REPO)
    parent=outside_inputs(parent,forbidden_roots)
    scratch_parent=outside_inputs(scratch_parent,forbidden_roots,scratch_parent=True)
    need(scratch_parent.is_dir(),'scratch_parent_missing')
    parent.mkdir(parents=True,exist_ok=True)
    output=outside_inputs(parent/('supplemental-synthetic-smoke-'+uuid.uuid4().hex),forbidden_roots)
    output.mkdir(exist_ok=False)
    with scratch_directory(scratch_parent,forbidden_roots,prefix='supplemental-synthetic-input-') as tmp:
        specs,hand,pins=make_fixture(Path(tmp))
        result=preflight(specs,hand,production=False,frozen_confirmed=True,pin_path=pins)
        for s in specs:result=scan_storage(result,s.key,scratch_parent=tmp,progress=lambda _:None)
        snapshot=publish(result,output/'snapshot',config_hash=result['provenance']['config_hash'])
        public=handoff(snapshot,output/'public');marker=verify_snapshot(snapshot)
        return {'synthetic_only':True,'public_files':len(public_paths(marker['ranges'])),'output_private':str(output),
                'checksums':{name:marker['checksums'][name] for name in sorted(public_paths(marker['ranges']))}}
