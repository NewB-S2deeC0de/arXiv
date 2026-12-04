import ast
import json
from pathlib import Path
import subprocess
import sys
import nbformat
import pytest
from supplemental_report.common import bootstrap,ReportError
from supplemental_report.smoke import run_smoke

ROOT=Path(__file__).resolve().parents[1]


def test_notebook_validate_compile_flags():
    notebook=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4);nbformat.validate(notebook)
    false_flags=set()
    for c in notebook.cells:
        if c.cell_type!='code':continue
        assert not c.outputs and c.execution_count is None
        code=''.join(c.source);compile(code,'cell','exec')
        for item in ast.walk(ast.parse(code)):
            if isinstance(item,ast.Assign) and isinstance(item.value,ast.Constant) and item.value.value is False:
                false_flags.update(t.id for t in item.targets if isinstance(t,ast.Name))
    assert {'CREATE_CODE_CHECKOUT','INSTALL_DEPENDENCIES','INSPECT_SESSION_METADATA','RUN_DRIVE_SMOKE','RUN_PREFLIGHT','FROZEN_CONFIRMED','SCAN_STORAGE','PUBLISH_SNAPSHOT','APPROVE_PARTIAL_INVENTORY','COPY_HANDOFF'}<=false_flags


def test_disposable_smoke_api(tmp_path):
    frozen=tmp_path/'frozen';frozen.mkdir()
    result=run_smoke(tmp_path/'drive',forbidden_roots=[frozen],scratch_parent=tmp_path)
    assert result['synthetic_only'] and result['public_files']==14
    with pytest.raises(ReportError):run_smoke(frozen/'child',forbidden_roots=[frozen])


def test_bootstrap_failure_modes(tmp_path):
    subprocess.run(['git','init','-q',str(tmp_path/'code')],check=True)
    root=tmp_path/'code'
    subprocess.run(['git','-C',str(root),'remote','add','origin','https://example.org/wrong'],check=True)
    with pytest.raises(ReportError,match='exact_reviewed'):bootstrap(root,'main')
    with pytest.raises(ReportError,match='wrong_code_remote'):bootstrap(root,'a'*40)


@pytest.mark.parametrize('flag,marker,freeze',[('SCAN_STORAGE','if SCAN_STORAGE:',True),('PUBLISH_SNAPSHOT','if PUBLISH_SNAPSHOT:',True),('PUBLISH_SNAPSHOT','if PUBLISH_SNAPSHOT:',False)])
def test_operator_stale_guard_clears_results(flag,marker,freeze):
    notebook=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4)
    cell=next(c for c in notebook.cells if c.cell_type=='code' and marker in c.source)
    source=cell.source.replace(flag+' = False',flag+' = True')
    env={'AUDIT':{'old':True},'SNAPSHOT':'old','BLOCKERS':[],'FROZEN_CONFIRMED':freeze,'CONFIG_HASH':'old','current_config_hash':lambda:'changed' if freeze else 'old'}
    with pytest.raises(RuntimeError):exec(compile(source,'operator-cell','exec'),env)
    assert env['AUDIT'] is None and env['SNAPSHOT'] is None


def test_unreviewed_additional_evidence_invalidates_cache():
    notebook=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4)
    cell=next(c for c in notebook.cells if c.cell_type=='code' and 'def current_config_hash' in c.source)
    function=next(n for n in ast.parse(cell.source).body if isinstance(n,ast.FunctionDef) and n.name=='current_config_hash')
    env={'AUDIT':{'old':True},'SNAPSHOT':'old','ADDITIONAL_EVIDENCE':('unreviewed',)}
    exec(compile(ast.Module(body=[function],type_ignores=[]),'config-function','exec'),env)
    with pytest.raises(RuntimeError):env['current_config_hash']()
    assert env['AUDIT'] is None and env['SNAPSHOT'] is None


def test_notebook_pin_exists_and_binds_current_runtime_bytes():
    """The operator pin must contain these fixes, not merely name an existing older SHA."""
    import hashlib,re
    from supplemental_report.common import code_binding
    notebook=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4)
    pins=[]
    for cell in notebook.cells:
        if cell.cell_type!='code':continue
        for node in ast.parse(cell.source).body:
            if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='EXPECTED_REVISION' for t in node.targets):pins.append(node.value.value)
    assert len(pins)==1 and re.fullmatch('[0-9a-f]{40}',pins[0])
    subprocess.run(['git','-C',str(ROOT),'cat-file','-e',pins[0]+'^{commit}'],check=True)
    for name,h in code_binding().items():
        raw=subprocess.check_output(['git','-C',str(ROOT),'show',pins[0]+':'+name])
        assert hashlib.sha256(raw).hexdigest()==h,name
