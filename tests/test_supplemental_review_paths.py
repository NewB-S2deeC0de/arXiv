"""P1-01: every rejected path must leave all frozen trees unchanged."""
from pathlib import Path
import hashlib
import pytest
from supplemental_report.common import ReportError,safe_path,outside_inputs,scratch_directory
from supplemental_report.preflight import scan_storage
from supplemental_report.publish import publish,handoff,check_destination
from supplemental_report.smoke import run_smoke
from test_supplemental_core import bundle,run,scanned


def tree_state(roots):
    result={}
    for root in roots:
        for p in [root,*root.rglob('*')]:
            s=p.stat();result[str(p)]=(s.st_mode,s.st_size,s.st_mtime_ns,hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return result


def test_snapshot_dotdot_rejected_without_writes(bundle,tmp_path):
    result=scanned(bundle,tmp_path);sibling=tmp_path/'sibling';sibling.mkdir()
    roots=[s.canonical for s in bundle[0]]+[bundle[0][0].recovery,*bundle[1].values()]
    before=tree_state(roots)
    dest=sibling/'..'/bundle[0][0].canonical.name/'forbidden'
    with pytest.raises(ReportError,match='overlap'):publish(result,dest,config_hash=result['provenance']['config_hash'])
    assert tree_state(roots)==before and not dest.exists()


def test_handoff_snapshot_and_configured_handoff_alias(bundle,tmp_path):
    result=scanned(bundle,tmp_path);snap=publish(result,tmp_path/'snapshot',config_hash=result['provenance']['config_hash'])
    sibling=tmp_path/'sibling';sibling.mkdir()
    with pytest.raises(ReportError,match='overlap'):handoff(snap,sibling/'..'/'snapshot'/'bad')
    result['private']['config']['handoffs']['m1']=str(sibling/'..'/bundle[1]['m1'].name)
    with pytest.raises(ReportError,match='overlap'):check_destination(bundle[1]['m1']/'bad',result)
    dest=check_destination(sibling/'..'/'normalized-new',result)
    assert dest==tmp_path/'normalized-new' and '..' not in dest.parts
    assert not (snap/'bad').exists() and not (bundle[1]['m1']/'bad').exists()


@pytest.mark.parametrize('kind',['canonical','recovery','export','m1','m2'])
def test_scan_scratch_never_inside_any_input(bundle,tmp_path,kind):
    result=run(bundle);spec=bundle[0][0]
    root=bundle[1][kind] if kind in ('m1','m2') else getattr(spec,kind)
    before=tree_state([root])
    with pytest.raises(ReportError,match='scratch_inside_input'):scan_storage(result,spec.key,scratch_parent=root,progress=lambda _:None)
    assert tree_state([root])==before


def test_smoke_rejects_frozen_scratch_before_output_or_fixture_write(tmp_path):
    frozen=tmp_path/'frozen';frozen.mkdir();before=tree_state([frozen])
    with pytest.raises(ReportError,match='scratch_inside_input'):
        run_smoke(tmp_path/'out',forbidden_roots=[frozen],scratch_parent=frozen)
    assert tree_state([frozen])==before and not (tmp_path/'out').exists()


def test_scratch_parent_ancestor_is_supported_actual_child_disjoint(tmp_path):
    content=tmp_path/'content';frozen=content/'drive'/'dataset';frozen.mkdir(parents=True)
    before=tree_state([frozen])
    with scratch_directory(content,[frozen],prefix='scratch-') as actual:
        assert not actual.is_relative_to(frozen) and not frozen.is_relative_to(actual)
        (actual/'payload').write_text('synthetic')
    assert tree_state([frozen])==before


def test_symlink_guards_remain_strict(tmp_path):
    frozen=tmp_path/'frozen';frozen.mkdir();alias=tmp_path/'alias';alias.symlink_to(frozen,target_is_directory=True)
    with pytest.raises(ReportError,match='linked'):outside_inputs(alias/'child',[])


def test_external_export_scratch_is_also_protected(bundle,tmp_path):
    from dataclasses import replace
    import shutil
    specs,hand,pins=bundle
    export=tmp_path/'external-export'/specs[1].export.name;export.parent.mkdir()
    shutil.copytree(specs[1].export,export)
    specs[1]=replace(specs[1],export=export)
    result=run(bundle);before=tree_state([export])
    with pytest.raises(ReportError,match='scratch_inside_input'):scan_storage(result,specs[1].key,scratch_parent=export)
    assert tree_state([export])==before
