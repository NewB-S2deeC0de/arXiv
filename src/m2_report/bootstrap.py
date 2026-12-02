"""Fail-fast checkout validation before any module/kernel import."""
from pathlib import Path
import subprocess
from .common import need


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()


def verify_checkout(root, expected_revision, *, allow_dirty=False):
    root=Path(root).resolve()
    remote=git(root,'remote','get-url','origin')
    need(remote in ('https://github.com/NewB-S2deeC0de/arXiv.git','git@github.com:NewB-S2deeC0de/arXiv.git'),'wrong_code_remote')
    need(expected_revision and not expected_revision.startswith('-'),'explicit_revision_required')
    actual=git(root,'rev-parse','HEAD')
    expected=git(root,'rev-parse','--verify',expected_revision+'^{commit}')
    need(actual==expected,'wrong_code_revision')
    dirty=bool(git(root,'status','--porcelain'))
    need(not dirty or allow_dirty is True,'dirty_code_checkout')
    need((root/'src/m2_report/preflight.py').is_file(),'missing_m2_report_module')
    return {'actual_sha':actual,'dirty':dirty,'expected_revision':expected_revision}
