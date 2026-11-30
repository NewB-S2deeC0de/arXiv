import hashlib
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from matching.candidate_pool import BIB_FIELDS, REF_FIELDS, build_candidate_pool
from matching.group_tools import build_group_inputs
from matching.candidate_pool import streaming_pool_fingerprint
from matching.labeling import LABEL_SCHEMA, pool_fingerprint


def source(tmp_path, member, pub, *, blank=False):
    root = tmp_path / member
    for name in ('M1', 'M2', 'Manual'):
        (root / name).mkdir(parents=True)
    bib = pa.Table.from_pylist([dict(arxiv_id=pub, citation_key='key',
        title=None if blank else 'Đối chiếu tác giả', authors=[] if blank else ['Nguyen, An'])],
        schema=pa.schema(BIB_FIELDS))
    refs = pa.Table.from_pylist([dict(arxiv_id=pub, ref_arxiv_id='ref', ref_title='Title')],
                               schema=pa.schema(REF_FIELDS))
    pq.write_table(bib, root / 'M2/bibtex.parquet')
    for name, table in [('papers', pa.table({'arxiv_id': [pub]})), ('references', refs),
                        ('reference_snapshots', pa.Table.from_pylist([dict(arxiv_id=pub,
                         version=1, scope='version_query', status='succeeded', reference_count=1)]))]:
        pq.write_table(table, root / f'M1/{name}.parquet')
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    population = hashlib.sha256(json.dumps([pub]).encode()).hexdigest()
    (root / 'M1/manifest.json').write_text(json.dumps({'input_fingerprint': population, 'checksums': {
        f'{name}.parquet': sha(root / f'M1/{name}.parquet')
        for name in ('papers', 'references', 'reference_snapshots')}}))
    (root / 'M2/manifest.json').write_text(json.dumps({'fingerprints': {'input': population}, 'validation': {'ok': True},
        'outputs': {'bibtex': {'sha256': sha(root / 'M2/bibtex.parquet')}}}))
    (root / 'M2/checkpoint.json').write_text(json.dumps({'processed': {pub: {'stats': dict(
        versions_total=1, versions_parsed=1, versions_empty=0, bibtex_after=1)}}}))
    fp = pool_fingerprint(build_candidate_pool(bib, refs))
    labels = pa.Table.from_pylist([dict(arxiv_id=pub, citation_key='key',
        groundtruth_arxiv_id=None if blank else 'ref',
        label_status='no_match' if blank else 'matched', reviewer=member,
        updated_at='2026-11-30T00:00:00+00:00')], schema=LABEL_SCHEMA)
    pq.write_table(labels.replace_schema_metadata({b'candidate_pool_sha256': fp.encode()}),
                   root / f'Manual/{member}.parquet')
    (root / f'Manual/{member}.json').write_text(json.dumps(dict(candidate_pool_sha256=fp,
        manual_assignments=[dict(arxiv_id=pub, owner=member, citation_keys=['key'])])))
    return dict(member=member, root=str(root), manual_plan=str(root / f'Manual/{member}.json'),
                manual_labels=str(root / f'Manual/{member}.parquet'))


def test_same_ids_counts_and_valid_file_hashes_cannot_hide_input_fingerprint_mismatch(tmp_path):
    s = source(tmp_path, 'a', 'p')
    from pathlib import Path
    path = Path(s['root']) / 'M2/manifest.json'
    manifest = json.loads(path.read_text())
    manifest['fingerprints']['input'] = 'another-population'
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='M1/M2 input fingerprint mismatch'):
        build_group_inputs([s], tmp_path / 'out')
    assert not (tmp_path / 'out/_SUCCESS').exists()


def test_missing_m2_manifest_requires_scoped_acceptance_and_remains_reduced(tmp_path):
    from pathlib import Path
    from matching.group_tools import _digest
    s = source(tmp_path, 'a', 'p')
    root = Path(s['root'])
    (root / 'M2/manifest.json').unlink()
    with pytest.raises(ValueError, match='Reduced source assurance'):
        build_group_inputs([s], tmp_path / 'blocked')
    s['compatibility_acceptance'] = dict(confirmed_by='Synthetic fixture reviewer',
        recorded_at='2026-11-30T00:00:00+00:00', reason='Test accepted limitation',
        limitations=['missing_m2_manifest', 'population_fingerprints_not_comparable_or_missing'],
        input_checksums={rel: _digest(root / rel) for rel in (
            'M1/manifest.json', 'M2/checkpoint.json', 'M2/bibtex.parquet')})
    report = build_group_inputs([s], tmp_path / 'accepted')
    assert report['source_assurance'] == 'reduced'
    assert not report['members'][0]['m1_m2_compatibility']['source_bytes_correspondence_verified']


def test_same_population_does_not_hide_manifest_checkpoint_version_input_mismatch(tmp_path):
    from pathlib import Path
    s = source(tmp_path, 'a', 'p')
    path = Path(s['root']) / 'M2/manifest.json'
    manifest = json.loads(path.read_text())
    manifest['input_fingerprints'] = {'p': 'different-source-version-bytes'}
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='checkpoint input fingerprints differ'):
        build_group_inputs([s], tmp_path / 'out')


def test_merge_preserves_fields_and_original_manual_fingerprints(tmp_path):
    sources = [source(tmp_path, 'first', 'p2'), source(tmp_path, 'second', 'p1', blank=True)]
    original = {s['manual_labels']: open(s['manual_labels'], 'rb').read() for s in sources}
    out = tmp_path / 'merged'
    report = build_group_inputs(sources, out)
    assert report['publications'] == 2 and report['manual_labels'] == 2
    assert report['manual_labels_requiring_evidence_check'] == 1
    assert not report['manual_ready_for_final_groundtruth']
    assert (out / '_SUCCESS').exists()
    pool = build_candidate_pool(out / 'm2/bibtex.parquet', out / 'm1/references.parquet')
    assert pool_fingerprint(pool) == report['candidate_pool_sha256']
    assert pool.entries['arxiv_id'].to_pylist() == ['p1', 'p2']
    for s in sources:
        assert open(s['manual_labels'], 'rb').read() == original[s['manual_labels']]
        copied = out / 'originals' / s['member'] / 'Manual' / (s['member'] + '.parquet')
        assert copied.read_bytes() == original[s['manual_labels']]
    provenance = pq.read_table(out / 'provenance/publication_sources.parquet').to_pylist()
    assert provenance == [dict(arxiv_id='p1', source_member='second'), dict(arxiv_id='p2', source_member='first')]
    with pytest.raises(FileExistsError):
        build_group_inputs(sources, out)


def test_overlap_rejected_without_success_marker(tmp_path):
    sources = [source(tmp_path, 'a', 'p'), source(tmp_path, 'b', 'p')]
    out = tmp_path / 'out'
    with pytest.raises(ValueError, match='multiple members'):
        build_group_inputs(sources, out)
    assert not (out / '_SUCCESS').exists()


def test_wrong_original_plan_is_not_rebound_to_group(tmp_path):
    s = source(tmp_path, 'a', 'p')
    plan = json.loads(open(s['manual_plan']).read())
    plan['candidate_pool_sha256'] = 'wrong'
    with open(s['manual_plan'], 'w') as handle:
        json.dump(plan, handle)
    out = tmp_path / 'out'
    with pytest.raises(ValueError, match='plan fingerprint mismatch'):
        build_group_inputs([s], out)
    assert not (out / '_SUCCESS').exists()


def test_duplicate_input_key_rejected_before_copying(tmp_path):
    s = source(tmp_path, 'a', 'p')
    path = tmp_path / 'a/M2/bibtex.parquet'
    table = pq.read_table(path)
    pq.write_table(pa.concat_tables([table, table]), path)
    with pytest.raises(ValueError, match='Duplicate identity'):
        build_group_inputs([s], tmp_path / 'out')


def test_m1_checksum_and_foreign_publication_are_not_silently_accepted(tmp_path):
    s = source(tmp_path, 'a', 'p')
    path = tmp_path / 'a/M1/references.parquet'
    rows = pq.read_table(path).to_pylist()
    rows[0]['arxiv_id'] = 'outside'
    pq.write_table(pa.Table.from_pylist(rows, schema=pa.schema(REF_FIELDS)), path)
    with pytest.raises(ValueError, match='outside member corpus'):
        build_group_inputs([s], tmp_path / 'out')
    rows[0]['arxiv_id'] = 'p'
    rows[0]['ref_title'] = 'Changed after snapshot'
    pq.write_table(pa.Table.from_pylist(rows, schema=pa.schema(REF_FIELDS)), path)
    with pytest.raises(ValueError, match='checksum mismatch'):
        build_group_inputs([s], tmp_path / 'out2')


def test_streaming_fingerprint_matches_legacy_with_unicode_and_missing_fields():
    bib = pa.Table.from_pylist([dict(arxiv_id='p2', citation_key='z', title='Độ chính xác'),
                              dict(arxiv_id='p1', citation_key='a', title=None)])
    refs = pa.Table.from_pylist([dict(arxiv_id='p2', ref_arxiv_id='r2'),
                               dict(arxiv_id='p1', ref_arxiv_id='r1')])
    assert streaming_pool_fingerprint(bib, refs) == pool_fingerprint(build_candidate_pool(bib, refs))
