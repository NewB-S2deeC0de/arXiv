import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from matching.auto_matcher import run_batched_auto
from matching.candidate_pool import build_candidate_pool
from matching.group_tools import freeze_auto, verify_freeze
from matching.group_tools import _digest, _write_json
from matching.labeling import pool_fingerprint


def setup_sources(tmp_path):
    corpus = tmp_path / 'corpus'
    for name in ('m1', 'm2', 'quality'):
        (corpus / name).mkdir(parents=True)
    bib = pa.Table.from_pylist([
        dict(arxiv_id='p1', citation_key='a', title='Matching title', authors=['Smith, A']),
        dict(arxiv_id='p1', citation_key='b', title='Another work', authors=['Jones, B']),
        dict(arxiv_id='p2', citation_key='a', title='Matching title', authors=['Smith, A']),
        dict(arxiv_id='p3', citation_key='a', title=None, authors=[]),
        dict(arxiv_id='p4', citation_key='a', title='Matching title', authors=['Smith, A']),
    ])
    refs = pa.Table.from_pylist([
        dict(arxiv_id=pub, ref_arxiv_id=ref, ref_title='Matching title', ref_authors=['A Smith'])
        for pub, ref in [('p1', 'r1'), ('p2', 'r1'), ('p3', 'r1'), ('p4', 'r1'), ('p4', 'r2')]])
    pool = build_candidate_pool(bib, refs)
    pq.write_table(pool.entries, corpus / 'm2/bibtex.parquet')
    pq.write_table(pool.references, corpus / 'm1/references.parquet')
    pq.write_table(pa.Table.from_pylist([
        dict(arxiv_id=pub, source_member='member', auto_eligible=pub != 'p2',
             exclusion_reasons=['manual_publication'] if pub == 'p2' else [])
        for pub in ('p1', 'p2', 'p3', 'p4')]), corpus / 'quality/publications.parquet')
    _write_json(corpus / 'manual_publications.json', dict(publications=['p2']))
    _write_json(corpus / 'manual_evidence_checks.json', [dict(arxiv_id='p2', pending=True)])
    checksums = {p.relative_to(corpus).as_posix(): _digest(p) for p in corpus.rglob('*') if p.is_file()}
    _write_json(corpus / 'corpus_manifest.json', dict(artifact_checksums=checksums,
                candidate_pool_sha256=pool_fingerprint(pool)))
    (corpus / '_SUCCESS').touch()
    run = tmp_path / 'auto'
    run_batched_auto(corpus / 'm2/bibtex.parquet', corpus / 'm1/references.parquet',
                     run, batch_publications=2, log=lambda _: None)
    return corpus, run


def test_freeze_excludes_manual_blank_and_ambiguous_keeps_all_selected_entries(tmp_path):
    corpus, run = setup_sources(tmp_path)
    original = _digest(corpus / 'manual_evidence_checks.json')
    output = tmp_path / 'freeze'
    manifest = freeze_auto(corpus, run, output, expected_publications=1)
    assert json.loads((output / 'selected_publications.json').read_text()) == ['p1']
    assert manifest['labeled_entries'] == 2
    assert manifest['counts'] == dict(matched=1, no_match=1, needs_review=0)
    assert not manifest['final_groundtruth_ready']
    assert _digest(corpus / 'manual_evidence_checks.json') == original
    assert verify_freeze(output) == manifest
    with pytest.raises(FileExistsError):
        freeze_auto(corpus, run, output)
    (output / 'selected_publications.json').write_text('[]')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        verify_freeze(output)


@pytest.mark.parametrize('mutation', ['empty', 'labels', 'evidence', 'queue', 'missing', 'corrupt'])
def test_freeze_rejects_incomplete_checksum_coverage_and_missing_or_corrupt_payload(tmp_path, mutation):
    corpus, run = setup_sources(tmp_path)
    path = run / 'summary.json'
    report = json.loads(path.read_text())
    if mutation == 'empty':
        report['output_checksums'] = {}
    elif mutation in ('labels', 'evidence', 'queue'):
        name = {'labels': 'auto_labels.parquet', 'evidence': 'pair_evidence.parquet',
                'queue': 'review_queue.parquet'}[mutation]
        report['output_checksums'].pop(name)
        if mutation == 'labels':
            target = run / 'auto_labels.parquet'
            table = pq.read_table(target)
            rows = table.to_pylist()
            rows[0].update(groundtruth_arxiv_id=None, label_status='no_match')
            pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), target)
    elif mutation == 'missing':
        (run / 'pair_evidence.parquet').unlink()
    else:
        (run / 'auto_labels.parquet').write_bytes(b'bad')
    path.write_text(json.dumps(report))
    out = tmp_path / 'frozen'
    with pytest.raises(ValueError, match='checksums|checksum mismatch'):
        freeze_auto(corpus, run, out)
    assert not (out / '_SUCCESS').exists()


def test_changed_selection_does_not_publish_or_silently_adjust_quota(tmp_path):
    corpus, run = setup_sources(tmp_path)
    output = tmp_path / 'freeze'
    with pytest.raises(ValueError, match='Selection changed'):
        freeze_auto(corpus, run, output, expected_publications=2)
    assert not output.exists()
    (corpus / 'manual_evidence_checks.json').write_text('[]')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        freeze_auto(corpus, run, output)


def test_verify_rejects_edited_manifest_and_incomplete_snapshot(tmp_path):
    corpus, run = setup_sources(tmp_path)
    output = tmp_path / 'freeze'
    freeze_auto(corpus, run, output)
    (output / 'freeze_manifest.json').write_text('{}')
    with pytest.raises(ValueError, match='manifest checksum'):
        verify_freeze(output)
    (output / '_SUCCESS').unlink()
    with pytest.raises(ValueError, match='incomplete'):
        verify_freeze(output)
