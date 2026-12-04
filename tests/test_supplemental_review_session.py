from pathlib import Path
import json
import nbformat
import pytest
from supplemental_report.common import ReportError,sha,write_json
from supplemental_report.preflight import scan_storage,sealed
from supplemental_report.publish import publish,public_paths
from supplemental_report.session import remember_snapshot,verify_current,handoff_current
from test_supplemental_core import bundle,scanned

ROOT=Path(__file__).resolve().parents[1]


def published(bundle,tmp_path):
    result=scanned(bundle,tmp_path);config=result['provenance']['config_hash']
    snap=publish(result,tmp_path/'snapshot',config_hash=config)
    binding=remember_snapshot(result,snap,config_hash=config)
    return result,snap,binding,config


def test_publish_rescan_cannot_verify_or_copy_old_snapshot(bundle,tmp_path):
    result,snap,binding,config=published(bundle,tmp_path)
    verify_current(result,snap,binding,config_hash=config,frozen_confirmed=True)
    scan_storage(result,bundle[0][0].key,scratch_parent=tmp_path,progress=lambda _:None)
    with pytest.raises(ReportError,match='snapshot_result_changed'):verify_current(result,snap,binding,config_hash=config,frozen_confirmed=True)
    with pytest.raises(ReportError):handoff_current(result,snap,binding,tmp_path/'no-copy',config_hash=config,frozen_confirmed=True)
    assert not (tmp_path/'no-copy').exists()


@pytest.mark.parametrize('change',['freeze','config','checksum','marker_rebaseline'])
def test_current_binding_checks_all_independent_expectations(bundle,tmp_path,change):
    result,snap,binding,config=published(bundle,tmp_path)
    if change in ('checksum','marker_rebaseline'):
        p=snap/'summary.json';obj=json.loads(p.read_text());obj['assigned_papers']=999;write_json(p,obj)
        if change=='marker_rebaseline':
            marker=json.loads((snap/'complete.json').read_text());marker['checksums']['summary.json']=sha(p);write_json(snap/'complete.json',marker)
    with pytest.raises(ReportError):verify_current(result,snap,binding,config_hash='changed' if change=='config' else config,frozen_confirmed=change!='freeze')


def code_cell(marker):
    n=nbformat.read(ROOT/'notebooks/prepare_supplemental_metrics.ipynb',as_version=4)
    return next(c.source for c in n.cells if c.cell_type=='code' and marker in c.source)


def test_notebook_rescan_clears_snapshot_even_after_success():
    env={'AUDIT':{'current':True},'SNAPSHOT':'old','SNAPSHOT_BINDING':{'old':True},'VERIFIED_MARKER':{},'PUBLIC_SHA256':{},
         'CONFIG_HASH':'same','FROZEN_CONFIRMED':True,'current_config_hash':lambda:'same','SCRATCH_PARENT':Path('/tmp'),
         'scan_storage':lambda result,*a,**k:result}
    source=code_cell('if SCAN_STORAGE:').replace('SCAN_STORAGE = False','SCAN_STORAGE = True').replace('RANGE_KEYS_TO_SCAN = []',"RANGE_KEYS_TO_SCAN = ['range-0']")
    exec(compile(source,'scan-cell','exec'),env)
    assert env['AUDIT']=={'current':True}
    assert all(env[k] is None for k in ('SNAPSHOT','SNAPSHOT_BINDING','VERIFIED_MARKER','PUBLIC_SHA256'))


@pytest.mark.parametrize('cell',['verify','handoff'])
def test_failed_or_changed_review_cell_clears_all_expectations(cell):
    def fail(*a,**k):raise ReportError('changed_review')
    env={'AUDIT':{},'SNAPSHOT':'old','SNAPSHOT_BINDING':{},'VERIFIED_MARKER':{},'PUBLIC_SHA256':{},
         'CONFIG_HASH':'old','FROZEN_CONFIRMED':False,'current_config_hash':lambda:'new','HANDOFF_DESTINATION':'unused',
         'verify_current':fail,'handoff_current':fail}
    source=code_cell('COPY_HANDOFF = False' if cell=='handoff' else "else: print('No current published snapshot")
    if cell=='handoff':source=source.replace('COPY_HANDOFF = False','COPY_HANDOFF = True')
    with pytest.raises(ReportError):exec(compile(source,'review-cell','exec'),env)
    assert all(env[k] is None for k in ('SNAPSHOT','SNAPSHOT_BINDING','VERIFIED_MARKER','PUBLIC_SHA256'))


def test_repeated_verification_cell_revalidates_same_current_result(bundle,tmp_path):
    result,snap,binding,config=published(bundle,tmp_path)
    env={'AUDIT':result,'SNAPSHOT':snap,'SNAPSHOT_BINDING':binding,'FROZEN_CONFIRMED':True,
         'current_config_hash':lambda:config,'verify_current':verify_current,'public_paths':public_paths,'json':json}
    source=code_cell("else: print('No current published snapshot")
    for _ in range(2):
        exec(compile(source,'verify-cell','exec'),env)
        assert len(env['PUBLIC_SHA256'])==14
