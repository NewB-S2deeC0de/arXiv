"""Tiny explicit synthetic Drive smoke; never reads existing production artifacts."""
from pathlib import Path
import tempfile
import uuid
from .common import need,safe_path
from .preflight import preflight,scan_storage
from .publish import publish,handoff,verify_snapshot,public_paths
from .synthetic import make_fixture


def run_smoke(parent,*,forbidden_roots,scratch_parent='/tmp'):
    parent=safe_path(parent,required=False)
    need(forbidden_roots,'explicit_frozen_roots_required')
    for root in forbidden_roots:
        root=Path(root).resolve()
        need(not parent.is_relative_to(root) and not root.is_relative_to(parent),'smoke_overlaps_frozen_input')
    parent.mkdir(parents=True,exist_ok=True)
    output=parent/('supplemental-synthetic-smoke-'+uuid.uuid4().hex)
    output.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='supplemental-synthetic-input-',dir=scratch_parent) as tmp:
        specs,hand,pins=make_fixture(Path(tmp))
        result=preflight(specs,hand,production=False,frozen_confirmed=True,pin_path=pins)
        for s in specs:result=scan_storage(result,s.key,scratch_parent=scratch_parent,progress=lambda _:None)
        snapshot=publish(result,output/'snapshot',config_hash=result['provenance']['config_hash'])
        public=handoff(snapshot,output/'public');marker=verify_snapshot(snapshot)
        return {'synthetic_only':True,'public_files':len(public_paths(marker['ranges'])),'output_private':str(output),
                'checksums':{name:marker['checksums'][name] for name in sorted(public_paths(marker['ranges']))}}
