import json
from pathlib import Path
import subprocess
import sys
import nbformat
import pytest
from m2_report.bootstrap import verify_checkout
from m2_report.common import ReportError


def git(root,*args):return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()

@pytest.fixture
def repo(tmp_path):
    root=tmp_path/'code';root.mkdir();git(root,'init','-q')
    git(root,'config','user.email','synthetic@example.invalid');git(root,'config','user.name','Synthetic test')
    git(root,'remote','add','origin','https://github.com/NewB-S2deeC0de/arXiv.git')
    p=root/'src/m2_report/preflight.py';p.parent.mkdir(parents=True);p.write_text('# synthetic module')
    git(root,'add','.');git(root,'commit','-qm','synthetic bootstrap fixture')
    return root


def test_bootstrap(repo):
    sha=git(repo,'rev-parse','HEAD');assert verify_checkout(repo,sha)['actual_sha']==sha
    (repo/'untracked').touch()
    with pytest.raises(ReportError,match='dirty'):verify_checkout(repo,sha)
    assert verify_checkout(repo,sha,allow_dirty=True)['dirty'] is True


def test_wrong_revision_and_missing_module(repo):
    sha=git(repo,'rev-parse','HEAD');(repo/'src/m2_report/preflight.py').unlink();git(repo,'add','.');git(repo,'commit','-qm','remove module')
    with pytest.raises(ReportError,match='wrong_code_revision'):verify_checkout(repo,sha)
    with pytest.raises(ReportError,match='missing_m2_report_module'):verify_checkout(repo,'HEAD')


def test_wrong_remote(repo):
    git(repo,'remote','set-url','origin','https://github.com/other/repo.git')
    with pytest.raises(ReportError,match='wrong_code_remote'):verify_checkout(repo,'HEAD')


def test_notebook_empty_compile_and_safety():
    root=Path(__file__).resolve().parents[1];book=nbformat.read(root/'notebooks/prepare_m2_report.ipynb',as_version=4);nbformat.validate(book)
    source=[]
    for i,c in enumerate(book.cells):
        if c.cell_type=='code':
            assert not c.outputs and c.execution_count is None
            compile(c.source,f'cell-{i}','exec');source.append(c.source)
    text='\n'.join(source)
    for flag in ('RUN_PREFLIGHT = False','FROZEN_CONFIRMED = False','PUBLISH_SNAPSHOT = False','COPY_HANDOFF = False','INSTALL_DEPENDENCIES = False'):
        assert flag in text
    assert 'run_parser' not in text and 'crawler' not in text
    assert "'pull'" not in text and "'reset'" not in text
