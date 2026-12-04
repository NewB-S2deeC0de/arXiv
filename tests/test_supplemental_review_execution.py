import copy
import pytest
import supplemental_report.common as common
from supplemental_report.common import ReportError,digest
from supplemental_report.preflight import validate_result,preflight
from test_supplemental_core import bundle


@pytest.fixture
def clean_execution(monkeypatch):
    state={'commit':'a'*40,'dirty':False,'module_hashes':common.code_binding()}
    monkeypatch.setattr(common,'git_info',lambda:copy.deepcopy(state))
    monkeypatch.setattr(common,'IMPORTED_REVISION',state['commit'])
    return state


def test_transitive_reused_modules_and_runtime_lock_are_bound():
    binding=common.code_binding()
    assert {'src/m2_report/__init__.py','src/m2_report/common.py','src/m2_report/metrics.py','src/m2_report/publish.py','src/supplemental_report/__init__.py','requirements-supplemental-report.txt'}<=binding.keys()


@pytest.mark.parametrize('change',['dirty','revision','publisher','dependency'])
def test_execution_rejects_changes_before_any_input_read(clean_execution,monkeypatch,change):
    identity=common.execution_identity('a'*40)
    if change=='dirty':clean_execution['dirty']=True
    elif change=='revision':clean_execution['commit']='b'*40
    elif change=='publisher':clean_execution['module_hashes']['src/m2_report/publish.py']='0'*64
    else:
        deps={**common.runtime_dependencies(),'pyarrow_installed':'99.0'}
        monkeypatch.setattr(common,'runtime_dependencies',lambda:deps)
    with pytest.raises(ReportError):common.execution_identity(identity['expected_revision'])


def test_production_preflight_gate_precedes_dataset_reads(bundle,clean_execution,monkeypatch):
    specs,hand,pins=bundle
    monkeypatch.setattr('supplemental_report.preflight.load_pins',lambda *a,**k:{'schema_version':1})
    clean_execution['dirty']=True
    with pytest.raises(ReportError,match='dirty_code'):preflight(specs,hand,frozen_confirmed=True,expected_revision='a'*40)


def test_validate_result_detects_same_code_new_revision(clean_execution):
    identity=common.execution_identity('a'*40)
    result={'provenance':{'production':True,'code':identity['code']},'private':{'config':{'expected_revision':'a'*40},'execution':identity}}
    result['seal']=digest(result)
    clean_execution['commit']='b'*40 # exactly the same selected code bytes
    with pytest.raises(ReportError,match='wrong_execution_revision'):validate_result(result)


def test_real_checkout_dirty_reused_module_and_equal_code_revision(tmp_path):
    """Own disposable repo: exercise real Git/file changes, never the shared checkout."""
    import os,subprocess,sys
    from pathlib import Path
    root=tmp_path/'code';root.mkdir()
    for folder in ('supplemental_report','m2_report'):
        target=root/'src'/folder;target.mkdir(parents=True)
        for source in (common.REPO/'src'/folder).glob('*.py'):(target/source.name).write_bytes(source.read_bytes())
    for name in ('config/supplemental-metrics-pins.json','docs/supplemental-metric-dictionary.md','requirements-supplemental-report.txt'):
        target=root/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes((common.REPO/name).read_bytes())
    def git(*args):return subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True,text=True)
    git('init','-q');git('config','user.name','Synthetic Test');git('config','user.email','test@example.invalid')
    git('add','.');git('commit','-qm','synthetic source')
    script='''
from pathlib import Path
import subprocess
from supplemental_report.common import execution_identity,ReportError
sha=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
execution_identity(sha)
p=Path('src/m2_report/publish.py');original=p.read_bytes();p.write_bytes(original+b'\\n# synthetic mutation\\n')
def rejected(expected):
    try:execution_identity(sha)
    except ReportError as exc:assert expected in str(exc),str(exc)
    else:raise AssertionError('execution gate accepted changed checkout')
rejected('dirty_code_checkout')
subprocess.run(['git','update-index','--assume-unchanged',str(p)],check=True)
rejected('imported_source_changed')
subprocess.run(['git','update-index','--no-assume-unchanged',str(p)],check=True)
p.write_bytes(original)
execution_identity(sha)
subprocess.run(['git','commit','--allow-empty','-qm','same code new revision'],check=True)
rejected('wrong_execution_revision')
'''
    subprocess.run([sys.executable,'-B','-c',script],cwd=root,env={**os.environ,'PYTHONPATH':str(root/'src'),'PYTHONDONTWRITEBYTECODE':'1'},check=True)


def test_new_expected_sha_cannot_relabel_already_imported_code(clean_execution):
    common.execution_identity('a'*40)
    clean_execution['commit']='b'*40
    with pytest.raises(ReportError,match='imported_revision_changed'):common.execution_identity('b'*40)
