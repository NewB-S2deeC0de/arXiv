"""P2-03: execute the real smoke cell against allowlisted top-level shortcuts."""
import hashlib
from pathlib import Path
import nbformat
import pytest
from supplemental_report.common import PINS,ReportError,load_pins
from supplemental_report.preflight import production_specs,resolve_specs
import supplemental_report.smoke as smoke

ROOT=Path(__file__).resolve().parents[1]


def tree_state(roots):
    state={}
    for root in roots:
        for path in (root,*root.rglob('*')):
            s=path.lstat()
            payload=str(path.readlink()) if path.is_symlink() else hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            state[str(path)]=(s.st_mode,s.st_size,s.st_mtime_ns,s.st_ino,payload)
    return state


@pytest.fixture
def shortcut_layout(tmp_path):
    project=tmp_path/'project';project.mkdir();specs=production_specs(project)
    for index,spec in enumerate(specs):
        spec.canonical.parent.mkdir(parents=True,exist_ok=True)
        if index in (0,3):
            target=tmp_path/f'corpus-{index}';target.mkdir()
            spec.canonical.symlink_to(target,target_is_directory=True)
        else:spec.canonical.mkdir()
        if spec.recovery:spec.recovery.mkdir(parents=True)
        spec.export.mkdir(parents=True)
        (spec.canonical/'protected.bin').write_bytes(b'synthetic frozen corpus')
        (spec.export/'protected.bin').write_bytes(b'synthetic frozen export')
        if spec.recovery:(spec.recovery/'protected.bin').write_bytes(b'synthetic recovery')
    handoffs={name:tmp_path/name for name in ('m1','m2')}
    for root in handoffs.values():root.mkdir();(root/'protected.bin').write_bytes(b'synthetic frozen handoff')
    resolved=resolve_specs(specs,load_pins(),production=True)
    roots=[s.canonical for s in resolved]+[s.export for s in resolved]+[s.recovery for s in resolved if s.recovery]+list(handoffs.values())
    return specs,resolved,handoffs,roots


def execute_smoke_cell(layout,tmp_path,*,output=None,scratch=None):
    specs,resolved,hand,roots=layout;calls=[]
    notebook=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4)
    source=next(c.source for c in notebook.cells if c.cell_type=='code' and 'if RUN_DRIVE_SMOKE:' in c.source)
    # Only operator configuration flag changes; actual resolver and smoke execute unmodified.
    source=source.replace('RUN_DRIVE_SMOKE = False','RUN_DRIVE_SMOKE = True')
    env={'SPECS':specs,'HANDOFFS':hand,'PIN_PATH':PINS,'OUTPUT_PARENT':output or tmp_path/'smoke-output',
         'SCRATCH_PARENT':scratch or tmp_path,'EXPECTED_REVISION':'synthetic-test-guard',
         'execution_identity':lambda expected:calls.append(expected)}
    exec(compile(source,'optional-smoke-cell','exec'),env)
    assert calls==['synthetic-test-guard']
    return env


def test_actual_smoke_cell_resolves_shortcuts_and_produces_fourteen_files(shortcut_layout,tmp_path,monkeypatch):
    specs,resolved,hand,roots=shortcut_layout;before=tree_state(roots)
    original=smoke.run_smoke;results=[]
    def record(*args,**kwargs):
        result=original(*args,**kwargs);results.append(result);return result
    monkeypatch.setattr(smoke,'run_smoke',record)
    env=execute_smoke_cell(shortcut_layout,tmp_path)
    assert specs[0].canonical.is_symlink() and specs[3].canonical.is_symlink()
    assert env['resolved_smoke_specs']==resolved
    assert resolved[3].export==specs[3].export.resolve()
    assert set(env['forbidden'])==set(roots)
    result,=results
    assert result['synthetic_only'] and result['public_files']==14
    assert len([p for p in (Path(result['output_private'])/'public').rglob('*') if p.is_file()])==14
    assert tree_state(roots)==before


@pytest.mark.parametrize('kind',['canonical','export','recovery','m1','m2'])
@pytest.mark.parametrize('destination',['output','scratch'])
def test_resolved_shortcuts_do_not_weaken_any_write_boundary(shortcut_layout,tmp_path,kind,destination):
    specs,resolved,hand,roots=shortcut_layout
    root=hand[kind] if kind in hand else getattr(resolved[0],kind)
    before=tree_state(roots)
    output=root/'forbidden' if destination=='output' else tmp_path/'smoke-output'
    scratch=root if destination=='scratch' else tmp_path
    with pytest.raises(ReportError,match='overlaps_input|scratch_inside_input'):
        execute_smoke_cell(shortcut_layout,tmp_path,output=output,scratch=scratch)
    assert tree_state(roots)==before and not output.exists()


def test_dotdot_output_into_resolved_shortcut_target_rejected(shortcut_layout,tmp_path):
    _,resolved,_,roots=shortcut_layout;before=tree_state(roots)
    sibling=tmp_path/'sibling';sibling.mkdir()
    output=sibling/'..'/resolved[0].canonical.name/'forbidden'
    with pytest.raises(ReportError,match='overlap'):execute_smoke_cell(shortcut_layout,tmp_path,output=output)
    assert tree_state(roots)==before and not output.exists()


def test_smoke_cell_still_rejects_unapproved_nested_export_link(shortcut_layout,tmp_path):
    specs,resolved,_,roots=shortcut_layout
    exports=resolved[3].canonical/'exports';moved=tmp_path/'moved-exports';exports.rename(moved)
    exports.symlink_to(moved,target_is_directory=True)
    before=tree_state(roots)
    with pytest.raises(ReportError,match='linked_input_path'):execute_smoke_cell(shortcut_layout,tmp_path)
    assert tree_state(roots)==before and not (tmp_path/'smoke-output').exists()
