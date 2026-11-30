from copy import deepcopy
import io
import tarfile

import pytest
import pyarrow as pa
import pyarrow.parquet as pq

from matching.groundtruth import validate_retained_no_match, verify_group_groundtruth, migrate_manual_table
from matching.group_tools import _digest, _write_json
from standardization.b3_policy import POLICY_ID, _digest as identity_digest


def evidence(tmp_path, publication='p'):
    raw = r'\bibitem{old} Author: Original work (1980).'
    text = 'prefix\n' + raw + '\nsuffix'
    span = dict(path='paper.tex', start=7, end=7 + len(raw))
    occurrence = dict(ref=dict(arxiv_id=publication, version=1, occurrence_id='block:0:entry:0'),
                      prepared=dict(entry=dict(raw=raw)), source_spans=[span])
    key = 'ref_' + identity_digest([POLICY_ID, publication,
        ['occurrence', 1, 'block:0:entry:0', identity_digest(occurrence)]])
    archive = tmp_path / f'{publication}v1.source'
    with tarfile.open(archive, 'w:gz') as handle:
        data = text.encode()
        info = tarfile.TarInfo('paper.tex')
        info.size = len(data)
        handle.addfile(info, io.BytesIO(data))
    label = dict(arxiv_id=publication, citation_key=key, label_status='no_match', groundtruth_arxiv_id=None,
                 reviewer='Original reviewer', updated_at='original time')
    refs = [dict(arxiv_id=publication, ref_arxiv_id='r', ref_title='Different work')]
    row = dict(arxiv_id=publication, citation_key=key, version=1, original_label=label,
               raw_bibitem=raw, source_spans=[span])
    review = dict(publication=publication, recovered_entries=[row], candidate_references=refs,
                  source_checksums={archive.name: _digest(archive)})
    exact = [dict(citation_key=key, version=1, occurrence=occurrence)]
    holds = [dict(arxiv_id=publication, citation_key=key)]
    return review, exact, [label], refs, holds


def test_source_bytes_and_canonical_keys_verified_without_changing_labels(tmp_path):
    review, exact, labels, refs, holds = evidence(tmp_path)
    before = deepcopy(labels)
    result = validate_retained_no_match(review, exact, tmp_path, labels, refs, holds)
    assert len(result) == 1
    assert labels == before


@pytest.mark.parametrize('mutation,expected', [
    ('hold', 'exactly all'), ('references', 'candidate set'),
    ('decision', 'decision changed'), ('occurrence', 'canonical citation key'),
    ('raw', 'Raw source evidence'), ('source', 'checksum mismatch'),
])
def test_changed_scope_decision_identity_or_source_blocks_verification(tmp_path, mutation, expected):
    review, exact, labels, refs, holds = evidence(tmp_path)
    if mutation == 'hold': holds.append(dict(arxiv_id='p', citation_key='unverified'))
    if mutation == 'references': refs = refs + [dict(arxiv_id='p', ref_arxiv_id='other')]
    if mutation == 'decision':
        labels = deepcopy(labels)
        labels[0]['reviewer'] = 'Someone else'
    if mutation == 'occurrence': exact[0]['occurrence']['ref']['occurrence_id'] = 'forged'
    if mutation == 'raw': review['recovered_entries'][0]['raw_bibitem'] = 'forged'
    if mutation == 'source': (tmp_path / 'pv1.source').write_bytes(b'changed')
    with pytest.raises(ValueError, match=expected):
        validate_retained_no_match(review, exact, tmp_path, labels, refs, holds)


def test_raw_span_must_actually_reconstruct_source_not_just_match_a_receipt(tmp_path):
    review, exact, labels, refs, holds = evidence(tmp_path)
    # Keep source archive intact but forge a self-consistent key for a false span.
    occurrence = exact[0]['occurrence']
    occurrence['source_spans'][0]['start'] += 1
    key = 'ref_' + identity_digest([POLICY_ID, 'p',
        ['occurrence', 1, occurrence['ref']['occurrence_id'], identity_digest(occurrence)]])
    exact[0]['citation_key'] = key
    for row in (labels[0], review['recovered_entries'][0], holds[0]): row['citation_key'] = key
    with pytest.raises(ValueError, match='Source bytes'):
        validate_retained_no_match(review, exact, tmp_path, labels, refs, holds)


def test_export_verifier_checks_manifest_and_all_artifacts(tmp_path):
    with pytest.raises(ValueError, match='incomplete'):
        verify_group_groundtruth(tmp_path)
    artifact = tmp_path / 'labels'
    artifact.write_text('original')
    _write_json(tmp_path / 'export_manifest.json', dict(artifact_checksums={'labels': _digest(artifact)}))
    (tmp_path / '_SUCCESS').write_text(_digest(tmp_path / 'export_manifest.json'))
    verify_group_groundtruth(tmp_path)
    artifact.write_text('changed')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        verify_group_groundtruth(tmp_path)


def test_migrated_fingerprint_survives_parquet_roundtrip_and_preserves_rows(tmp_path):
    table = pa.table({'reviewer': ['Kiên'], 'updated_at': ['unchanged'], 'label_status': ['no_match']})
    table = table.replace_schema_metadata({b'candidate_pool_sha256': b'old', b'other': b'keep'})
    result = migrate_manual_table(table, 'group', 'original-checksum')
    pq.write_table(result, tmp_path / 'labels.parquet')
    loaded = pq.read_table(tmp_path / 'labels.parquet')
    assert loaded.equals(table, check_metadata=False)
    assert loaded.schema.metadata == {b'candidate_pool_sha256': b'group',
        b'original_candidate_pool_sha256': b'old', b'other': b'keep',
        b'original_file_sha256': b'original-checksum'}
    assert table.schema.metadata[b'candidate_pool_sha256'] == b'old'


def test_acceptance_is_scoped_to_real_confirmer_and_actual_entry_count():
    from matching.groundtruth import validate_acceptance
    verified=[dict(arxiv_id='p',citation_key='k')]
    accepted=dict(confirmed_by=dict(name='Actual confirmer'),recorded_at='2026-11-30T00:00:00Z',
        confirmation_basis='Explicit recorded instruction',decision='retain_original_no_match',
        entries=verified,entry_count=1,original_manual_sha256='original',candidate_pool_sha256='pool')
    assert validate_acceptance(accepted,verified,'original','pool')['entry_count']==1
    for field in ('confirmed_by','recorded_at','confirmation_basis'):
        broken=deepcopy(accepted);broken.pop(field)
        with pytest.raises(ValueError): validate_acceptance(broken,verified,'original','pool')
    broken=deepcopy(accepted);broken['entry_count']=5
    with pytest.raises(ValueError,match='exactly'):validate_acceptance(broken,verified,'original','pool')
    with pytest.raises(ValueError,match='another'):validate_acceptance(accepted,verified,'changed','pool')


def test_evidence_collection_zero_holds_and_two_independent_publications(tmp_path):
    from matching.groundtruth import validate_evidence_cases
    assert validate_evidence_cases([], [], {}, [], 'group') == []
    cases, holds, originals, references = [], [], {}, []
    for member in ('first', 'second'):
        directory = tmp_path / member
        directory.mkdir()
        review, exact, labels, refs, pending = evidence(directory, publication=f'pub-{member}')
        # Each case has its own source, original manual bytes and acceptance.
        original = directory / f'{member}.parquet'
        pq.write_table(pa.Table.from_pylist(labels), original)
        review.update(original_manual_filename=original.name, original_manual_sha256=_digest(original))
        _write_json(directory / 'review.json', review)
        _write_json(directory / 'exact.json', exact)
        pending[0]['member'] = member
        holds.extend(pending)
        originals[member] = (original, None, pa.Table.from_pylist(labels))
        references.extend(refs)
        accepted = dict(confirmed_by=dict(name='Synthetic fixture confirmer'),
            recorded_at='2026-11-30T00:00:00Z', confirmation_basis='Test fixture only',
            decision='retain_original_no_match', entries=pending, entry_count=1,
            original_manual_sha256=_digest(original), candidate_pool_sha256='group')
        _write_json(directory / 'acceptance.json', accepted)
        cases.append(dict(source_member=member, publication=f'pub-{member}', evidence_review=directory / 'review.json',
            exact_recovery=directory / 'exact.json', evidence_source_root=directory,
            acceptance=directory / 'acceptance.json'))
    # Independent publications cannot borrow another member's receipt.
    assert len(validate_evidence_cases(cases, holds, originals, references, 'group')) == 2
    with pytest.raises(ValueError, match='exactly all'):
        validate_evidence_cases(cases[:1], holds, originals, references, 'group')
    broken = deepcopy(cases)
    del broken[1]['acceptance']
    with pytest.raises(ValueError, match='scoped acceptance'):
        validate_evidence_cases(broken, holds, originals, references, 'group')


@pytest.mark.parametrize('with_cases', [False, True])
def test_four_member_export_with_no_evidence_holds_needs_no_evidence_paths(tmp_path, with_cases):
    from matching.auto_matcher import run_batched_auto
    from matching.group_tools import freeze_auto
    from matching.candidate_pool import BIB_FIELDS, REF_FIELDS, build_candidate_pool, pool_fingerprint
    from matching.groundtruth import export_group_groundtruth
    from matching.labeling import LABEL_SCHEMA
    freeze = tmp_path / 'freeze'
    corpus = tmp_path / 'corpus'
    provenance, entries, refs, manual = [], [], [], []
    cases, pending_holds, acceptances = [], [], []
    for member in ('first', 'second', 'third', 'fourth'):
        pubs = [f'{member}-p{i}' for i in range(7)]
        local_entries = [dict(arxiv_id=pub, citation_key=f'k{k:02}', title='Unrelated work', authors=['Author'])
                         for i, pub in enumerate(pubs) for k in range(20 if i < 5 else 1)]
        local_refs = [dict(arxiv_id=pub, ref_arxiv_id=f'r-{pub}', ref_title='Different title',
                           ref_authors=['Someone Else']) for pub in pubs]
        recovered = None
        if with_cases and member in ('first', 'second'):
            evidence_root = tmp_path / 'case-source' / member
            evidence_root.mkdir(parents=True)
            review, exact, _, _, held = evidence(evidence_root, publication=pubs[0])
            local_entries[0]['citation_key'] = held[0]['citation_key']
            pending_holds.append(dict(held[0], member=member))
            recovered = (review, exact, evidence_root)
        bib = pa.Table.from_pylist(local_entries, schema=pa.schema(BIB_FIELDS))
        references = pa.Table.from_pylist(local_refs, schema=pa.schema(REF_FIELDS))
        fp = pool_fingerprint(build_candidate_pool(bib, references))
        directory = corpus / 'originals' / member / 'Manual'
        directory.mkdir(parents=True)
        labels = [dict(arxiv_id=r['arxiv_id'], citation_key=r['citation_key'], label_status='no_match',
            groundtruth_arxiv_id=None, reviewer=member, updated_at='2026-11-30T00:00:00Z')
            for r in local_entries if r['arxiv_id'] in pubs[:5]]
        pq.write_table(pa.Table.from_pylist(labels, schema=LABEL_SCHEMA).replace_schema_metadata(
            {b'candidate_pool_sha256': fp.encode()}), directory / f'{member}.parquet')
        _write_json(directory / f'{member}.json', dict(member=member, candidate_pool_sha256=fp, manual_assignments=[
            dict(arxiv_id=pub, owner=member, citation_keys=[r['citation_key'] for r in labels
                                                         if r['arxiv_id'] == pub]) for pub in pubs[:5]]))
        if recovered:
            review, exact, evidence_root = recovered
            review.update(original_manual_filename=f'{member}.parquet',
                          original_manual_sha256=_digest(directory / f'{member}.parquet'),
                          candidate_references=[r for r in references.to_pylist() if r['arxiv_id'] == pubs[0]])
            review['recovered_entries'][0]['original_label'] = labels[0]
            _write_json(evidence_root / 'review.json', review)
            _write_json(evidence_root / 'exact.json', exact)
            acceptances.append((evidence_root / 'acceptance.json', review, labels[0]))
            cases.append(dict(source_member=member, publication=pubs[0], evidence_review=evidence_root / 'review.json',
                exact_recovery=evidence_root / 'exact.json', evidence_source_root=evidence_root,
                acceptance=evidence_root / 'acceptance.json'))
        manual.extend(pubs[:5])
        provenance.extend(dict(arxiv_id=pub, source_member=member) for pub in pubs)
        entries.extend(local_entries)
        refs.extend(local_refs)
    pool = build_candidate_pool(pa.Table.from_pylist(entries, schema=pa.schema(BIB_FIELDS)),
                                pa.Table.from_pylist(refs, schema=pa.schema(REF_FIELDS)))
    fp = pool_fingerprint(pool)
    for path, review, label in acceptances:
        _write_json(path, dict(confirmed_by=dict(name='Synthetic fixture confirmer'),
            recorded_at='2026-11-30T00:00:00Z', confirmation_basis='Synthetic test only',
            decision='retain_original_no_match', entries=[label], entry_count=1,
            original_manual_sha256=review['original_manual_sha256'], candidate_pool_sha256=fp))
    for name in ('m1', 'm2', 'provenance', 'quality'):
        (corpus / name).mkdir()
    pq.write_table(pool.entries, corpus / 'm2/bibtex.parquet')
    pq.write_table(pool.references, corpus / 'm1/references.parquet')
    pq.write_table(pa.table({'arxiv_id': [r['arxiv_id'] for r in provenance]}), corpus / 'm1/papers.parquet')
    pq.write_table(pa.Table.from_pylist(provenance), corpus / 'provenance/publication_sources.parquet')
    _write_json(corpus / 'manual_publications.json', dict(publications=manual))
    _write_json(corpus / 'manual_evidence_checks.json', pending_holds)
    pq.write_table(pa.Table.from_pylist([dict(**row,
        auto_eligible=row['arxiv_id'] not in manual,
        exclusion_reasons=['manual_publication'] if row['arxiv_id'] in manual else [])
        for row in provenance]), corpus / 'quality/publications.parquet')
    _write_json(corpus / 'corpus_manifest.json', dict(candidate_pool_sha256=fp,
        outputs={name: dict(sha256=_digest(corpus / name), rows=pq.ParquetFile(corpus / name).metadata.num_rows)
                 for name in ('m2/bibtex.parquet', 'm1/references.parquet', 'm1/papers.parquet')},
        artifact_checksums={p.relative_to(corpus).as_posix(): _digest(p)
                            for p in corpus.rglob('*') if p.is_file()}))
    (corpus / '_SUCCESS').touch()
    selected = sorted(set(r['arxiv_id'] for r in provenance) - set(manual))
    automatic = tmp_path / 'automatic'
    run_batched_auto(corpus / 'm2/bibtex.parquet', corpus / 'm1/references.parquet',
                     automatic, publications=selected, log=lambda _: None)
    freeze_auto(corpus, automatic, freeze, expected_publications=8)
    corpus = freeze / 'inputs'
    output = tmp_path / 'export'
    report = export_group_groundtruth(freeze, output, evidence_cases=cases)
    assert report['manual_entries'] == 400 and report['groundtruth_rows'] == 408
    assert report['verified_retained_manual_entries'] == len(pending_holds)
    assert verify_group_groundtruth(output)['status'] == 'ready'
    from matching.groundtruth import assemble_handoff, verify_handoff
    portable = tmp_path / 'portable'
    assert assemble_handoff(output, freeze, portable)['retained_manual_evidence_verified'] == len(pending_holds)
    assert verify_handoff(portable, bibtex=corpus / 'm2/bibtex.parquet',
        references=corpus / 'm1/references.parquet', papers=corpus / 'm1/papers.parquet')['corpus_validation'] == 'passed'
    if with_cases:
        import json
        import shutil
        for mutation in ('missing', 'duplicate', 'archive_unpinned', 'candidates'):
            changed = tmp_path / ('portable-' + mutation)
            shutil.copytree(portable, changed)
            manifest_path = changed / 'e1_handoff/manifest.json'
            manifest = json.loads(manifest_path.read_text())
            inventory_path = changed / manifest['release_artifacts']['evidence_cases']
            inventory = json.loads(inventory_path.read_text())
            if mutation == 'missing':
                inventory['cases'].pop()
            elif mutation == 'duplicate':
                inventory['cases'].append(inventory['cases'][0])
            else:
                review_path = changed / inventory['cases'][0]['evidence_review']
                review = json.loads(review_path.read_text())
                if mutation == 'archive_unpinned':
                    relative = inventory['cases'][0]['evidence_source_root'] + '/' + next(iter(review['source_checksums']))
                    manifest['artifact_checksums'].pop(relative)
                else:
                    review['candidate_references'][0]['ref_title'] = 'Tampered candidate title'
                    _write_json(review_path, review)
                    manifest['artifact_checksums'][review_path.relative_to(changed).as_posix()] = _digest(review_path)
            _write_json(inventory_path, inventory)
            manifest['artifact_checksums'][inventory_path.relative_to(changed).as_posix()] = _digest(inventory_path)
            _write_json(manifest_path, manifest)
            (manifest_path.parent / '_SUCCESS').write_text(_digest(manifest_path))
            with pytest.raises(ValueError, match='exactly all|duplicate case|coverage|candidate set'):
                verify_handoff(changed, bibtex=corpus / 'm2/bibtex.parquet',
                    references=corpus / 'm1/references.parquet', papers=corpus / 'm1/papers.parquet')
        return
    # Optional stale paths from a previous invocation are ignored, never read or copied.
    second = tmp_path / 'export-with-stale-paths'
    report = export_group_groundtruth(freeze, second, evidence_review=tmp_path / 'does-not-exist',
        exact_recovery=tmp_path / 'also-missing', evidence_source_root=tmp_path / 'old-source',
        evidence_cases=[{'stale': 'not a case for this corpus'}])
    assert report['groundtruth_rows'] == 408 and not list((second / 'verification').glob('case-*'))
    # Exercise the actual CLI: JSON must not be eagerly opened by argparse glue.
    import os
    from pathlib import Path
    import subprocess
    import sys
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'),
               PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
    command = [sys.executable, '-m', 'matching.groundtruth', 'group', '--freeze', str(freeze),
               '--out', str(tmp_path / 'cli-export'), '--evidence-cases', str(tmp_path / 'missing-cases.json')]
    result = subprocess.run(command, env=env, capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'cli-export/_SUCCESS').exists()
    assembled = subprocess.run([sys.executable, '-m', 'matching.groundtruth', 'assemble-handoff',
        '--export', str(output), '--freeze', str(freeze), '--out', str(tmp_path / 'cli-portable')],
        env=env, capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert assembled.returncode == 0, assembled.stderr
    assert (tmp_path / 'cli-portable/groundtruth.parquet').read_bytes() == (output / 'dataset/groundtruth.parquet').read_bytes()
    # With a real hold, the same missing path must fail, never fabricate acceptance.
    _write_json(corpus / 'manual_evidence_checks.json', [dict(member='first', arxiv_id='first-p0', citation_key='k00')])
    import json
    manifest = json.loads((freeze / 'freeze_manifest.json').read_text())
    manifest['artifact_checksums']['inputs/manual_evidence_checks.json'] = _digest(corpus / 'manual_evidence_checks.json')
    corpus_manifest = json.loads((corpus / 'corpus_manifest.json').read_text())
    corpus_manifest['artifact_checksums']['manual_evidence_checks.json'] = _digest(corpus / 'manual_evidence_checks.json')
    _write_json(corpus / 'corpus_manifest.json', corpus_manifest)
    manifest['artifact_checksums']['inputs/corpus_manifest.json'] = _digest(corpus / 'corpus_manifest.json')
    _write_json(freeze / 'freeze_manifest.json', manifest)
    (freeze / '_SUCCESS').write_text(_digest(freeze / 'freeze_manifest.json'))
    command[command.index('--out') + 1] = str(tmp_path / 'cli-blocked')
    result = subprocess.run(command, env=env, capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode != 0 and 'missing-cases.json' in result.stderr
    assert not (tmp_path / 'cli-blocked/_SUCCESS').exists()
