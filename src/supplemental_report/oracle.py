"""Offline verification of committed pins against immutable report Git objects."""
import hashlib
import json
import subprocess
from .common import load_pins,need


def verify_git_oracle(git_dir):
    pins=load_pins();commit=pins['report_commit']
    def read(path):
        data=subprocess.check_output(['git','--git-dir='+str(git_dir),'show',commit+':'+path])
        need(len(data)<=10_000_000,'oracle_byte_budget');return data
    checked=0
    for milestone,expected in pins['handoffs'].items():
        fixture=json.loads(read(f'tests/fixtures/{milestone}_expected_sha256.json'))
        need(fixture==expected,'oracle_fixture_mismatch')
        for name,h in expected.items():
            need(hashlib.sha256(read(f'data/{milestone}/{name}')).hexdigest()==h,'oracle_handoff_mismatch');checked+=1
    m1=json.loads(read('data/m1/provenance.json'));m2=json.loads(read('data/m2/provenance.json'))
    need(m1['source_commit']==pins['m1_producer'] and m2['code']==pins['m2_producer'],'oracle_producer_mismatch')
    for row in m1['ranges']:
        key=row['key'];pin=pins['ranges'][key]
        need(row['manifest_sha256']==pin['export_manifest_sha256'] and row['export']==pin['export_id'],'oracle_export_mismatch')
        need(row['contributing_run_ids']==pin['run_ids'] and row['range']==pin['range'],'oracle_assignment_mismatch')
        need(m2['ranges'][key]['input_sha256']==pin['m2_inputs'],'oracle_coverage_mismatch')
    for path,h in pins['oracle_sources'].items():need(hashlib.sha256(read(path)).hexdigest()==h,'oracle_source_mismatch')
    return {'report_commit':commit,'verified_handoff_files':checked,'evidence':'immutable_git_bytes_only'}
