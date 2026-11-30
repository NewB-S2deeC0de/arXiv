import hashlib
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from matching.groundtruth import GROUNDTRUTH_SCHEMA
from matching.groundtruth import verify_handoff


def pin(root):
    manifest = root / 'e1_handoff/manifest.json'
    data = json.loads(manifest.read_text())
    data['artifact_checksums'] = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob('*') if p.is_file() and p.name not in ('manifest.json', '_SUCCESS')}
    manifest.write_text(json.dumps(data))
    (manifest.parent / '_SUCCESS').write_text(hashlib.sha256(manifest.read_bytes()).hexdigest())


def delivery(tmp_path):
    support = tmp_path / 'e1_handoff'
    (support / 'manual').mkdir(parents=True)
    rows = [dict(arxiv_id=pub, citation_key='k', groundtruth_arxiv_id=None, partition=part)
            for pub, part in [('manual1', 'valid'), ('auto1', 'valid'),
                              ('manual2', 'test'), ('auto2', 'test')]]
    pq.write_table(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA), tmp_path / 'groundtruth.parquet')
    pq.write_table(pa.Table.from_pylist([dict(arxiv_id=r['arxiv_id'], partition=r['partition'],
        label_pool='manual' if r['arxiv_id'].startswith('manual') else 'auto',
        labeled_entries=1, bibtex_entries=1) for r in rows]), support / 'publication_split.parquet')
    pq.write_table(pa.Table.from_pylist([{k: v for k, v in r.items() if k != 'partition'}
        for r in rows if r['arxiv_id'].startswith('manual')]), support / 'manual/original.parquet')
    (support / 'manifest.json').write_text(json.dumps(dict(members=1, groundtruth_rows=4,
                                                         partition_entries=dict(valid=2, test=2))))
    pin(tmp_path)
    return tmp_path


def test_portable_handoff_and_checksum_failure(tmp_path):
    root = delivery(tmp_path)
    report = verify_handoff(root, mode='integrity')
    assert report['groundtruth_rows'] == 4 and report['manual_rows'] == 2
    (root / 'groundtruth.parquet').write_bytes(b'changed')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        verify_handoff(root, mode='integrity')


def test_changed_manual_decision_is_rejected_even_with_updated_receipt(tmp_path):
    root = delivery(tmp_path)
    path = root / 'e1_handoff/manual/original.parquet'
    rows = pq.read_table(path).to_pylist()
    rows[0]['groundtruth_arxiv_id'] = 'different'
    pq.write_table(pa.Table.from_pylist(rows), path)
    pin(root)
    with pytest.raises(ValueError, match='Manual decisions changed'):
        verify_handoff(root, mode='integrity')


def test_groundtruth_cannot_cross_its_publication_partition(tmp_path):
    root = delivery(tmp_path)
    path = root / 'groundtruth.parquet'
    rows = pq.read_table(path).to_pylist()
    rows[0]['partition'] = 'train'
    pq.write_table(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA), path)
    pin(root)
    with pytest.raises(ValueError, match='assigned partition'):
        verify_handoff(root, mode='integrity')


@pytest.mark.parametrize('module,commands', [
    ('candidate_pool', []), ('auto_matcher', []), ('labeling', []),
    ('labeling', ['plan']), ('groundtruth', []), ('groundtruth', ['group']),
    ('groundtruth', ['verify-handoff']), ('group_tools', ['inputs']),
    ('group_tools', ['freeze']),
])
def test_consolidated_cli_entrypoints_are_available(module, commands):
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / 'src'), PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-m', 'matching.' + module, *commands, '--help'],
                            cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout.lower()


def strict_delivery(tmp_path):
    from collections import Counter
    from pathlib import Path
    from matching.candidate_pool import BIB_FIELDS, REF_FIELDS, build_candidate_pool, pool_fingerprint
    from matching.groundtruth import AUDIT_SCHEMA, split_publications
    from matching.labeling import LABEL_SCHEMA

    root, corpus = tmp_path / 'release', tmp_path / 'corpus'
    support = root / 'e1_handoff'
    for folder in ('manual', 'plans', 'provenance'):
        (support / folder).mkdir(parents=True)
    corpus.mkdir()
    manual, auto = {f'm{i}' for i in range(5)}, {'a0', 'a1'}
    pubs = sorted(manual | auto)
    bib = pa.Table.from_pylist([dict(arxiv_id=p, citation_key=f'k{i:02}', title=f'Work {i}')
                               for p in pubs for i in range(20)], schema=pa.schema(BIB_FIELDS))
    refs = pa.Table.from_pylist([dict(arxiv_id=p, ref_arxiv_id='r', ref_title='Different work')
                                for p in pubs], schema=pa.schema(REF_FIELDS))
    paper = pa.table({'arxiv_id': pubs})
    inputs = {}
    for name, table in (('bibtex', bib), ('references', refs), ('papers', paper)):
        path = corpus / (name + '.parquet'); pq.write_table(table, path)
        inputs[name] = dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), rows=table.num_rows)
    fp = pool_fingerprint(build_candidate_pool(bib, refs))
    partition = split_publications(manual, auto, members=1, seed=42)
    rows = [dict(arxiv_id=p, citation_key=f'k{i:02}', groundtruth_arxiv_id=None, partition=partition[p])
            for p in pubs for i in range(20)]
    pq.write_table(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA), root / 'groundtruth.parquet')
    splits = [dict(arxiv_id=p, partition=partition[p], label_pool='manual' if p in manual else 'auto',
                   owner='Owner' if p in manual else None, labeled_entries=20, bibtex_entries=20) for p in pubs]
    pq.write_table(pa.Table.from_pylist(splits), support / 'publication_split.parquet')
    original = [dict(arxiv_id=r['arxiv_id'], citation_key=r['citation_key'], groundtruth_arxiv_id=None,
                     label_status='no_match', reviewer='Owner', updated_at='original') for r in rows if r['arxiv_id'] in manual]
    manual_path = support / 'manual/owner.parquet'
    pq.write_table(pa.Table.from_pylist(original, schema=LABEL_SCHEMA).replace_schema_metadata(
        {b'candidate_pool_sha256': fp.encode()}), manual_path)
    plan_path = support / 'plans/owner.json'
    plan_path.write_text(json.dumps(dict(member='member1', candidate_pool_sha256=fp,
        manual_assignments=[dict(arxiv_id=p, owner='member1', citation_keys=[f'k{i:02}' for i in range(20)]) for p in sorted(manual)])))
    receipts = [dict(filename='owner.parquet', original_sha256=hashlib.sha256(manual_path.read_bytes()).hexdigest(),
        original_plan_sha256=hashlib.sha256(plan_path.read_bytes()).hexdigest(), source_pool_sha256=fp,
        group_pool_sha256=fp, labels=100, publications=sorted(manual))]
    (support / 'manual_migration_receipts.json').write_text(json.dumps(receipts))
    (support / 'validation_report.json').write_text(json.dumps(dict(status='ready')))
    audit = [dict(arxiv_id=r['arxiv_id'], citation_key=r['citation_key'], groundtruth_arxiv_id=None,
                  label_status='no_match', source_kind='manual' if r['arxiv_id'] in manual else 'auto',
                  source_path='source', reviewer='Owner' if r['arxiv_id'] in manual else None, reason=None) for r in rows]
    pq.write_table(pa.Table.from_pylist(audit, schema=AUDIT_SCHEMA), support / 'label_audit.parquet')
    policy = dict(name='fixture', title_threshold=0.85)
    matcher = support / 'provenance/matcher.txt'; matcher.write_text('fixture matcher implementation')
    metadata = {
        'corpus_manifest': dict(candidate_pool_sha256=fp, outputs={
            'm2/bibtex.parquet': inputs['bibtex'], 'm1/references.parquet': inputs['references'], 'm1/papers.parquet': inputs['papers']}),
        'freeze_manifest': dict(candidate_pool_sha256=fp, policy=policy, selected_publications=2, labeled_entries=40),
        'auto_run_config': dict(policy=policy,matcher_implementation_sha256=hashlib.sha256(matcher.read_bytes()).hexdigest(),
            input_checksums={name: inputs[name]['sha256'] for name in ('bibtex','references')}),
        'auto_run_summary': dict(candidate_pool_sha256=fp, policy=policy),
        'selected_publications': sorted(auto), 'manual_evidence_holds': [],
    }
    artifacts = dict(matcher_implementation=matcher.relative_to(root).as_posix())
    for name, value in metadata.items():
        path = support / 'provenance' / (name + '.json')
        path.write_text(json.dumps(value)); artifacts[name] = path.relative_to(root).as_posix()
    pq.write_table(pa.Table.from_pylist([dict(arxiv_id=p, selected=p in auto, needs_review=0,
        insufficient_evidence_entries=0, bibtex_entries=20) for p in pubs]), support / 'provenance/selection.parquet')
    pq.write_table(pa.Table.from_pylist([dict(arxiv_id=p, source_member='member1') for p in pubs]),
                   support / 'provenance/sources.parquet')
    artifacts.update(selection_ledger='e1_handoff/provenance/selection.parquet',
                     publication_sources='e1_handoff/provenance/sources.parquet')
    manifest = dict(members=1, seed=42, publication_population=7, manual_publications=5, manual_entries=100,
        auto_publications=2, auto_entries=40, groundtruth_rows=140, candidate_pool_sha256=fp,
        partition_entries=dict(Counter(r['partition'] for r in rows)),
        partition_publications={p: dict(Counter(r['label_pool'] for r in splits if r['partition'] == p)) for p in ('train', 'valid', 'test')},
        release_artifacts=artifacts, input_artifacts=inputs)
    (support / 'manifest.json').write_text(json.dumps(manifest)); pin(root)
    return root, corpus


def test_strict_release_and_real_corpus_validation(tmp_path):
    root, corpus = strict_delivery(tmp_path)
    report = verify_handoff(root, bibtex=corpus / 'bibtex.parquet', references=corpus / 'references.parquet', papers=corpus / 'papers.parquet')
    assert report['release_quota_passed'] and report['corpus_validation'] == 'passed'
    assert report['manual_owners']['Owner'] == dict(publications=5, entries=100)
    assert report['real_bibtex_keys'] == 140


def test_small_integrity_fixture_is_not_a_strict_release(tmp_path):
    with pytest.raises(ValueError, match='required release manifest'):
        verify_handoff(delivery(tmp_path))


@pytest.mark.parametrize('mutation,message', [('partition','partition enum'),('pool','label_pool enum'),
    ('missing_receipt','checksum coverage'),('missing_manifest','required release manifest'),
    ('totals','Per-pool totals'),('plan','Manual keys differ')])
def test_strict_release_rejects_contract_and_provenance_errors(tmp_path, mutation, message):
    root, _ = strict_delivery(tmp_path)
    support = root / 'e1_handoff'
    manifest_path = support / 'manifest.json'; manifest = json.loads(manifest_path.read_text())
    if mutation in ('partition', 'pool'):
        path=support/'publication_split.parquet';rows=pq.read_table(path).to_pylist()
        rows[0]['partition' if mutation=='partition' else 'label_pool']='invalid'
        pq.write_table(pa.Table.from_pylist(rows),path)
    if mutation=='missing_receipt': (support/'manual_migration_receipts.json').unlink()
    if mutation=='missing_manifest': manifest.pop('manual_entries')
    if mutation=='totals': manifest['auto_entries'] += 1
    if mutation=='plan':
        path=support/'plans/owner.json';plan=json.loads(path.read_text());plan['manual_assignments'][0]['citation_keys'].pop()
        path.write_text(json.dumps(plan))
        receipts=json.loads((support/'manual_migration_receipts.json').read_text())
        receipts[0]['original_plan_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
        (support/'manual_migration_receipts.json').write_text(json.dumps(receipts))
    manifest_path.write_text(json.dumps(manifest));pin(root)
    with pytest.raises(ValueError,match=message): verify_handoff(root)


def test_strict_release_rejects_manual_publication_below_twenty_entries(tmp_path):
    from collections import Counter
    root,_=strict_delivery(tmp_path);support=root/'e1_handoff'
    path=root/'groundtruth.parquet';table=pq.read_table(path);rows=table.to_pylist()
    removed=next(r for r in rows if r['arxiv_id']=='m0')
    rows=[r for r in rows if r is not removed]
    pq.write_table(pa.Table.from_pylist(rows,schema=table.schema),path)
    path=support/'manual/owner.parquet';table=pq.read_table(path)
    manual=[r for r in table.to_pylist() if (r['arxiv_id'],r['citation_key'])!=(removed['arxiv_id'],removed['citation_key'])]
    pq.write_table(pa.Table.from_pylist(manual,schema=table.schema),path)
    path=support/'publication_split.parquet';split=pq.read_table(path).to_pylist()
    for row in split:
        if row['arxiv_id']=='m0': row['labeled_entries']=19
    pq.write_table(pa.Table.from_pylist(split),path)
    path=support/'manifest.json';manifest=json.loads(path.read_text());manifest.update(groundtruth_rows=139,manual_entries=99,
        partition_entries=dict(Counter(r['partition'] for r in rows)))
    path.write_text(json.dumps(manifest));pin(root)
    with pytest.raises(ValueError,match='20-entry quota'): verify_handoff(root)


def test_deep_verifier_rejects_target_not_in_real_same_publication_candidates(tmp_path):
    from matching.groundtruth import AUDIT_SCHEMA
    root,corpus=strict_delivery(tmp_path);path=root/'groundtruth.parquet';table=pq.read_table(path);rows=table.to_pylist()
    changed=next(r for r in rows if r['arxiv_id']=='a0');changed['groundtruth_arxiv_id']='not-a-real-reference'
    pq.write_table(pa.Table.from_pylist(rows,schema=table.schema),path)
    path=root/'e1_handoff/label_audit.parquet';audit=pq.read_table(path).to_pylist()
    for row in audit:
        if (row['arxiv_id'],row['citation_key'])==(changed['arxiv_id'],changed['citation_key']):
            row.update(label_status='matched',groundtruth_arxiv_id='not-a-real-reference')
    pq.write_table(pa.Table.from_pylist(audit,schema=AUDIT_SCHEMA),path);pin(root)
    with pytest.raises(ValueError,match='target not in same-publication'):
        verify_handoff(root,bibtex=corpus/'bibtex.parquet',references=corpus/'references.parquet',papers=corpus/'papers.parquet')


def test_strict_release_enforces_percentage_auto_quota(tmp_path):
    root,_=strict_delivery(tmp_path);path=root/'e1_handoff/manifest.json';manifest=json.loads(path.read_text())
    manifest['publication_population']=1000;path.write_text(json.dumps(manifest));pin(root)
    with pytest.raises(ValueError,match='Auto publication quota'):verify_handoff(root)


def test_strict_release_enforces_quota_for_each_actual_reviewer(tmp_path):
    from matching.groundtruth import AUDIT_SCHEMA
    root,_=strict_delivery(tmp_path);support=root/'e1_handoff'
    path=support/'manual/owner.parquet';table=pq.read_table(path);rows=table.to_pylist()
    for row in rows:
        if row['arxiv_id']=='m0':row['reviewer']='Other reviewer'
    pq.write_table(pa.Table.from_pylist(rows,schema=table.schema),path)
    receipts=json.loads((support/'manual_migration_receipts.json').read_text());receipts[0]['original_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    (support/'manual_migration_receipts.json').write_text(json.dumps(receipts))
    path=support/'publication_split.parquet';rows=pq.read_table(path).to_pylist()
    for row in rows:
        if row['arxiv_id']=='m0':row['owner']='Other reviewer'
    pq.write_table(pa.Table.from_pylist(rows),path);pin(root)
    with pytest.raises(ValueError,match='Per-reviewer manual quota'):verify_handoff(root)


def test_strict_release_requires_checksums_for_original_manual_files(tmp_path):
    root,_=strict_delivery(tmp_path);path=root/'e1_handoff/manifest.json';manifest=json.loads(path.read_text())
    manifest['artifact_checksums'].pop('e1_handoff/manual/owner.parquet');path.write_text(json.dumps(manifest))
    (path.parent/'_SUCCESS').write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError,match='checksum coverage'):verify_handoff(root)


@pytest.mark.parametrize('mutation', ['clean', 'archive', 'manifest', 'traversal'])
def test_external_release_archive_is_pinned_and_verified_before_publication(tmp_path, mutation):
    import zipfile
    from matching.groundtruth import fetch_handoff
    root, _ = strict_delivery(tmp_path)
    archive = tmp_path / 'handoff.zip'
    with zipfile.ZipFile(archive, 'w') as package:
        for path in root.rglob('*'):
            if path.is_file():
                package.write(path, path.relative_to(root).as_posix())
        if mutation == 'traversal':
            package.writestr('../escape.txt', 'unsafe')
    locator = tmp_path / 'locator.json'
    metadata = dict(release_id='synthetic', archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        handoff_manifest_sha256=hashlib.sha256((root / 'e1_handoff/manifest.json').read_bytes()).hexdigest())
    if mutation == 'archive':
        metadata['archive_sha256'] = '0' * 64
    if mutation == 'manifest':
        metadata['handoff_manifest_sha256'] = '0' * 64
    locator.write_text(json.dumps(metadata))
    output = tmp_path / 'downloaded'
    if mutation == 'clean':
        report = fetch_handoff(locator, output, archive=archive)
        assert report['status'] == 'passed'
        assert (output / 'groundtruth.parquet').read_bytes() == (root / 'groundtruth.parquet').read_bytes()
    else:
        with pytest.raises(ValueError, match='checksum mismatch|differs from locator|Unsafe'):
            fetch_handoff(locator, output, archive=archive)
        assert not output.exists() and not (tmp_path / 'escape.txt').exists()
