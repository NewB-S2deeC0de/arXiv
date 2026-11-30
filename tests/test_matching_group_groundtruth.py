from copy import deepcopy
import io
import tarfile

import pytest
import pyarrow as pa
import pyarrow.parquet as pq

from matching.groundtruth import validate_retained_no_match, verify_group_groundtruth, migrate_manual_table
from matching.group_tools import _digest, _write_json
from standardization.b3_policy import POLICY_ID, _digest as identity_digest


def evidence(tmp_path):
    raw = r'\bibitem{old} Author: Original work (1980).'
    text = 'prefix\n' + raw + '\nsuffix'
    span = dict(path='paper.tex', start=7, end=7 + len(raw))
    occurrence = dict(ref=dict(arxiv_id='p', version=1, occurrence_id='block:0:entry:0'),
                      prepared=dict(entry=dict(raw=raw)), source_spans=[span])
    key = 'ref_' + identity_digest([POLICY_ID, 'p',
        ['occurrence', 1, 'block:0:entry:0', identity_digest(occurrence)]])
    archive = tmp_path / 'pv1.source'
    with tarfile.open(archive, 'w:gz') as handle:
        data = text.encode()
        info = tarfile.TarInfo('paper.tex')
        info.size = len(data)
        handle.addfile(info, io.BytesIO(data))
    label = dict(arxiv_id='p', citation_key=key, label_status='no_match', groundtruth_arxiv_id=None,
                 reviewer='Original reviewer', updated_at='original time')
    refs = [dict(arxiv_id='p', ref_arxiv_id='r', ref_title='Different work')]
    row = dict(arxiv_id='p', citation_key=key, version=1, original_label=label,
               raw_bibitem=raw, source_spans=[span])
    review = dict(publication='p', recovered_entries=[row], candidate_references=refs,
                  source_checksums={archive.name: _digest(archive)})
    exact = [dict(citation_key=key, version=1, occurrence=occurrence)]
    holds = [dict(arxiv_id='p', citation_key=key)]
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
