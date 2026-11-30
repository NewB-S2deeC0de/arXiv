"""Groundtruth merge, publication splits, group migration and handoff validation."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import argparse
import hashlib
import json
import shutil
import tarfile
import tempfile
import zipfile

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .auto_matcher import AUTO_LABEL_SCHEMA, verify_auto_output
from .candidate_pool import (
    build_candidate_pool,
    pool_fingerprint,
    streaming_pool_fingerprint,
    _read_parquet,
)
from .group_tools import verify_freeze, _digest, _json, _write_json
from .labeling import _exclusive_progress, _load_labels


# ------------------------------------------------------------------------
# Groundtruth
# ------------------------------------------------------------------------


PARTITION_TYPE = pa.dictionary(pa.int8(), pa.string())
GROUNDTRUTH_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('citation_key', pa.string(), nullable=False),
    pa.field('groundtruth_arxiv_id', pa.string()),
    pa.field('partition', PARTITION_TYPE, nullable=False),
])
AUDIT_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('citation_key', pa.string(), nullable=False),
    pa.field('groundtruth_arxiv_id', pa.string()),
    pa.field('label_status', pa.string(), nullable=False),
    pa.field('source_kind', pa.string(), nullable=False),
    pa.field('source_path', pa.string(), nullable=False),
    pa.field('reviewer', pa.string()),
    pa.field('reason', pa.string()),
])
SPLIT_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('label_pool', pa.string(), nullable=False),
    pa.field('owner', pa.string()),
    pa.field('partition', PARTITION_TYPE, nullable=False),
    pa.field('labeled_entries', pa.int64(), nullable=False),
    pa.field('bibtex_entries', pa.int64(), nullable=False),
])


def split_publications(manual, automatic, *, members=3, seed=42):
    """Xếp hạng bằng hash seed/ID để kết quả độc lập thứ tự file đầu vào."""
    if type(members) is not int or members < 1 or type(seed) is not int:
        raise ValueError('members phải nguyên dương và seed phải là số nguyên')
    manual, automatic = set(manual), set(automatic)
    if manual & automatic:
        raise ValueError('Publication manual và auto phải tách biệt')
    if len(manual) < 5 * members or len(automatic) < 2 * members:
        raise ValueError('Chưa đủ publication để chia tập theo số thành viên')
    result = {}
    for pool_name, publications in (('manual', manual), ('auto', automatic)):
        def rank(publication):
            value = json.dumps([seed, pool_name, publication], ensure_ascii=False)
            return hashlib.sha256(value.encode('utf-8')).hexdigest(), publication
        ordered = sorted(publications, key=rank)
        for index, publication in enumerate(ordered):
            partition = 'test' if index < members else 'valid' if index < 2 * members else 'train'
            result[publication] = partition
    return result


def _auto_rows(directory, fingerprint, entries, candidate_ids):
    directory = Path(directory)
    report = verify_auto_output(directory)
    if report.get('candidate_pool_sha256') != fingerprint:
        raise ValueError(f'Auto labels thuộc snapshot khác: {directory}')
    table = pq.ParquetFile(directory / 'auto_labels.parquet').read()
    if not table.schema.equals(AUTO_LABEL_SCHEMA):
        raise ValueError('Schema auto labels không hợp lệ')
    seen = set()
    for row in table.to_pylist():
        key = (row['arxiv_id'], row['citation_key'])
        target, status = row['groundtruth_arxiv_id'], row['label_status']
        if key not in entries or key in seen:
            raise ValueError(f'Khóa auto label không hợp lệ hoặc bị lặp: {key}')
        seen.add(key)
        valid = (
            status == 'matched' and target in candidate_ids.get(key[0], set())
        ) or (status in {'no_match', 'needs_review'} and target is None)
        if not valid:
            raise ValueError(f'Quyết định auto không hợp lệ: {key}')
        yield row


@dataclass(frozen=True)
class GroundtruthResult:
    groundtruth: pa.Table | None
    publication_split: pa.Table | None
    audit: pa.Table
    report: dict


def prepare_groundtruth(pool, *, publication_universe, manual_paths=(), auto_runs=(),
                        review_paths=(), members=3, seed=42, manual_owners=None):
    """Chặn output khi thiếu nhãn/quota, có review hoặc xung đột.

    publication_universe lấy từ papers M1 của toàn bộ corpus đã chốt.
    manual_owners chỉ cần khi một publication có nhiều người cùng gán nhãn.
    """
    if type(members) is not int or members < 1 or type(seed) is not int:
        raise ValueError('members phải nguyên dương và seed phải là số nguyên')
    universe = set(publication_universe)
    if not universe or any(not isinstance(pub, str) or not pub or pub != pub.strip() for pub in universe):
        raise ValueError('Cần danh sách publication hợp lệ của toàn corpus')
    entry_keys = {(row['arxiv_id'], row['citation_key']) for row in pool.entries.to_pylist()}
    if {key[0] for key in entry_keys} - universe:
        raise ValueError('Có BibTeX publication nằm ngoài papers corpus được cung cấp')
    candidate_ids = defaultdict(set)
    for row in pool.references.to_pylist():
        candidate_ids[row['arxiv_id']].add(row['ref_arxiv_id'])
    # Large group corpora must not materialize the full canonical JSON string.
    from .candidate_pool import streaming_pool_fingerprint
    fingerprint = streaming_pool_fingerprint(pool.entries, pool.references)
    audit_rows = []
    for source_kind, paths in (('manual', manual_paths), ('auto_review', review_paths)):
        for path in sorted(set(map(Path, paths))):
            labels = _load_labels(path, fingerprint, entry_keys, candidate_ids)
            if not path.is_file():
                raise FileNotFoundError(path)
            for row in labels.values():
                audit_rows.append(dict(
                    arxiv_id=row['arxiv_id'], citation_key=row['citation_key'],
                    groundtruth_arxiv_id=row['groundtruth_arxiv_id'],
                    label_status=row['label_status'], source_kind=source_kind,
                    source_path=str(path), reviewer=row['reviewer'], reason=None))
    for directory in sorted(set(map(Path, auto_runs))):
        for row in _auto_rows(directory, fingerprint, entry_keys, candidate_ids):
            audit_rows.append(dict(
                arxiv_id=row['arxiv_id'], citation_key=row['citation_key'],
                groundtruth_arxiv_id=row['groundtruth_arxiv_id'],
                label_status=row['label_status'], source_kind='auto',
                source_path=str(directory), reviewer=None, reason=row['reason']))
    grouped = defaultdict(list)
    kinds = defaultdict(set)
    reviewers = defaultdict(set)
    for row in audit_rows:
        grouped[row['arxiv_id'], row['citation_key']].append(row)
        kinds[row['arxiv_id']].add(row['source_kind'])
        if row['reviewer']:
            reviewers[row['arxiv_id']].add(row['reviewer'])
    issues = []
    merged = {}
    resolved_reviews = 0
    for key, rows in sorted(grouped.items()):
        reviewed = [row for row in rows if row['source_kind'] == 'auto_review']
        effective = rows
        if reviewed:
            original = [row for row in rows if row['source_kind'] != 'auto_review']
            if not original or any(row['source_kind'] != 'auto' or row['label_status'] != 'needs_review'
                                   for row in original):
                issues.append(dict(code='invalid_review_target', arxiv_id=key[0], citation_key=key[1]))
                continue
            effective = reviewed
        decisions = {(row['label_status'], row['groundtruth_arxiv_id']) for row in effective}
        if len(decisions) > 1:
            issues.append(dict(code='conflicting_labels', arxiv_id=key[0], citation_key=key[1],
                               sources=sorted({row['source_path'] for row in rows})))
        elif effective[0]['label_status'] == 'needs_review':
            issues.append(dict(code='unresolved_review', arxiv_id=key[0], citation_key=key[1]))
        else:
            merged[key] = effective[0]['groundtruth_arxiv_id']
            resolved_reviews += bool(reviewed)
    manual = {pub for pub, sources in kinds.items() if 'manual' in sources}
    automatic = {pub for pub, sources in kinds.items() if 'auto' in sources}
    for publication in sorted(manual & automatic):
        issues.append(dict(code='mixed_label_pools', arxiv_id=publication))
    owners = {}
    if manual_owners is not None and not isinstance(manual_owners, dict):
        raise ValueError('manual_owners phải là object publication → reviewer')
    manual_owners = manual_owners or {}
    if set(manual_owners) - manual:
        raise ValueError('manual_owners chứa publication ngoài pool manual')
    for publication in sorted(manual):
        available = reviewers[publication]
        owner = manual_owners.get(publication)
        if owner is None and len(available) == 1:
            owner = next(iter(available))
        if owner not in available:
            issues.append(dict(code='manual_owner_required', arxiv_id=publication,
                               reviewers=sorted(available)))
        else:
            owners[publication] = owner
    entry_counts = Counter(key[0] for key in entry_keys)
    labeled_counts = Counter(key[0] for key in merged)
    for publication in sorted(manual):
        if labeled_counts[publication] < 20:
            issues.append(dict(code='manual_below_20_entries', arxiv_id=publication,
                               count=labeled_counts[publication]))
    for publication in sorted(automatic):
        if labeled_counts[publication] != entry_counts[publication]:
            issues.append(dict(code='auto_incomplete', arxiv_id=publication,
                labeled=labeled_counts[publication], expected=entry_counts[publication]))
    owner_counts = Counter(owners.values())
    required_auto = max(2 * members, (len(universe) - len(manual) + 9) // 10)
    if len(manual) < 5 * members:
        issues.append(dict(code='manual_publication_quota', actual=len(manual), required=5 * members))
    if sum(labeled_counts[pub] for pub in manual) < 100 * members:
        issues.append(dict(code='manual_entry_quota', required=100 * members))
    if len(owner_counts) != members or any(count < 5 for count in owner_counts.values()):
        issues.append(dict(code='manual_owner_quota', actual=dict(sorted(owner_counts.items())),
                           required_members=members, required_publications_per_member=5))
    if len(automatic) < required_auto:
        issues.append(dict(code='auto_publication_quota', actual=len(automatic), required=required_auto))
    audit_rows.sort(key=lambda row: (row['arxiv_id'], row['citation_key'],
                                    row['source_kind'], row['source_path']))
    report = dict(
        status='blocked' if issues else 'ready',
        candidate_pool_sha256=fingerprint, members=members, seed=seed,
        publication_universe=sorted(universe), population_size=len(universe),
        manual_publications=sorted(manual), auto_publications=sorted(automatic),
        required_auto_publications=required_auto, labeled_entries=len(merged),
        resolved_review_entries=resolved_reviews,
        duplicate_agreements=sum(len(rows) - 1 for rows in grouped.values()
            if len({(r['label_status'], r['groundtruth_arxiv_id']) for r in rows}) == 1),
        issues=issues,
    )
    audit = pa.Table.from_pylist(audit_rows, schema=AUDIT_SCHEMA)
    if issues:
        return GroundtruthResult(None, None, audit, report)
    partition = split_publications(manual, automatic, members=members, seed=seed)
    rows = [dict(arxiv_id=pub, citation_key=key, groundtruth_arxiv_id=target,
                 partition=partition[pub]) for (pub, key), target in sorted(merged.items())]
    split = [dict(arxiv_id=pub, label_pool='manual' if pub in manual else 'auto',
                  owner=owners.get(pub), partition=part, labeled_entries=labeled_counts[pub],
                  bibtex_entries=entry_counts[pub]) for pub, part in sorted(partition.items())]
    return GroundtruthResult(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA),
                             pa.Table.from_pylist(split, schema=SPLIT_SCHEMA), audit, report)


def write_groundtruth(result, output):
    """Ghi report cả khi blocked; chỉ xuất groundtruth khi mọi kiểm tra đạt."""
    output = Path(output)
    reserved = ['label_audit.parquet', 'validation_report.json', 'groundtruth.parquet',
                'publication_split.parquet', '_SUCCESS']
    with _exclusive_progress(output / 'groundtruth.parquet'):
        for name in reserved:
            if (output / name).exists():
                raise FileExistsError(output / name)
        pq.write_table(result.audit, output / 'label_audit.parquet')
        (output / 'validation_report.json').write_text(
            json.dumps(result.report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if result.groundtruth is not None:
            pq.write_table(result.groundtruth, output / 'groundtruth.parquet')
            pq.write_table(result.publication_split, output / 'publication_split.parquet')
            (output / '_SUCCESS').touch()


def _groundtruth_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bibtex', type=Path, required=True)
    parser.add_argument('--references', type=Path, required=True)
    parser.add_argument('--papers', type=Path, required=True)
    parser.add_argument('--manual', type=Path, action='append', default=[])
    parser.add_argument('--auto', type=Path, action='append', default=[])
    parser.add_argument('--review', type=Path, action='append', default=[])
    parser.add_argument('--owners', type=Path)
    parser.add_argument('--members', type=int, default=3)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    pool = build_candidate_pool(args.bibtex, args.references)
    papers = _read_parquet(args.papers)
    if 'arxiv_id' not in papers.column_names:
        parser.error('papers thiếu cột arxiv_id')
    owners = json.loads(args.owners.read_text(encoding='utf-8')) if args.owners else None
    result = prepare_groundtruth(pool, publication_universe=papers['arxiv_id'].to_pylist(),
        manual_paths=args.manual, auto_runs=args.auto, review_paths=args.review, manual_owners=owners,
        members=args.members, seed=args.seed)
    write_groundtruth(result, args.out)
    print(json.dumps(result.report, ensure_ascii=False, indent=2))
    if result.report['status'] != 'ready':
        raise SystemExit(2)


# ------------------------------------------------------------------------
# Group groundtruth
# ------------------------------------------------------------------------


def migrate_manual_table(table, fingerprint, original_checksum):
    metadata = dict(table.schema.metadata or {})
    original_fingerprint = metadata[b'candidate_pool_sha256']
    # Arrow normalizes str keys to bytes. Mixing both creates duplicate metadata
    # keys and can leave the old fingerprint effective after a Parquet roundtrip.
    metadata[b'candidate_pool_sha256'] = fingerprint.encode('ascii')
    metadata[b'original_candidate_pool_sha256'] = original_fingerprint
    metadata[b'original_file_sha256'] = original_checksum.encode('ascii')
    return table.replace_schema_metadata(metadata)


def validate_retained_no_match(review, exact, source_root, labels, references, holds):
    """Check raw source spans and reproduce all occurrence-based canonical keys."""
    from standardization.b3_policy import POLICY_ID, _digest as identity_digest

    indexed = {(r['arxiv_id'], r['citation_key']): r for r in labels}
    held = {(r['arxiv_id'], r['citation_key']) for r in holds}
    if len(held) != len(holds):
        raise ValueError('Duplicate outstanding evidence holds')
    rows = review['recovered_entries']
    keys = [(r['arxiv_id'], r['citation_key']) for r in rows]
    if len(set(keys)) != len(keys) or set(keys) != held:
        raise ValueError('Verification must cover exactly all outstanding evidence holds')
    pub = review['publication']
    expected_refs = sorted((r for r in references if r['arxiv_id'] == pub), key=lambda r: r['ref_arxiv_id'])
    if sorted(review['candidate_references'], key=lambda r: r['ref_arxiv_id']) != expected_refs:
        raise ValueError('Verification candidate set differs from frozen inputs')
    exact_by_key = {r['citation_key']: r for r in exact}
    if len(exact_by_key) != len(exact) or set(exact_by_key) != {k[1] for k in held}:
        raise ValueError('Exact source recovery does not cover the held entries')
    for name, checksum in review['source_checksums'].items():
        path = (source_root / name).resolve()
        if not path.is_relative_to(source_root.resolve()) or _digest(path) != checksum:
            raise ValueError('Source archive checksum mismatch')
    for row in rows:
        key = (row['arxiv_id'], row['citation_key'])
        label = indexed.get(key)
        if label != row['original_label'] or label['label_status'] != 'no_match' or label['groundtruth_arxiv_id'] is not None:
            raise ValueError('Original no-match decision changed')
        recovered = exact_by_key[key[1]]
        occurrence = recovered['occurrence']
        ref = occurrence['ref']
        if ref['arxiv_id'] != pub or ref['version'] != row['version'] or recovered['version'] != row['version']:
            raise ValueError('Recovered occurrence scope differs')
        identity = ['occurrence', ref['version'], ref['occurrence_id'], identity_digest(occurrence)]
        canonical = 'ref_' + identity_digest([POLICY_ID, pub, identity])
        if canonical != row['citation_key']:
            raise ValueError('Cannot reproduce canonical citation key')
        entry = occurrence['prepared']['entry']
        if entry['raw'] != row['raw_bibitem'] or occurrence['source_spans'] != row['source_spans']:
            raise ValueError('Raw source evidence differs')
        archive_name = f'{pub}v{row["version"]}.source'
        if archive_name not in review['source_checksums']:
            raise ValueError('Source archive is not pinned')
        spans = row['source_spans']
        if not spans:
            raise ValueError('Missing exact source spans')
        raw_parts = []
        with tarfile.open(source_root / archive_name) as archive:
            for span in spans:
                member = archive.getmember(span['path'])
                if not member.isfile():
                    raise ValueError('Source span must identify a regular file')
                with archive.extractfile(member) as handle:
                    text = handle.read().decode('utf-8-sig')
                if not 0 <= span['start'] < span['end'] <= len(text):
                    raise ValueError('Invalid source span bounds')
                raw_parts.append(text[span['start']:span['end']])
        if ''.join(raw_parts) != entry['raw']:
            raise ValueError('Source bytes do not reproduce raw bibliography entry')
    return rows


def validate_acceptance(acceptance, verified, original_checksum, fingerprint):
    """An explicit, scoped confirmation record; a Boolean CLI flag is insufficient."""
    actor = acceptance.get('confirmed_by', {})
    if not isinstance(actor, dict) or not isinstance(actor.get('name'), str) or not actor['name'].strip():
        raise ValueError('Acceptance must identify the actual confirmer')
    if not acceptance.get('recorded_at') or not acceptance.get('confirmation_basis'):
        raise ValueError('Acceptance needs a recorded time and actual confirmation basis')
    try:
        recorded = datetime.fromisoformat(acceptance['recorded_at'])
    except (TypeError, ValueError):
        raise ValueError('Acceptance recorded time must be an ISO timestamp') from None
    if recorded.tzinfo is None:
        raise ValueError('Acceptance recorded time must include timezone')
    if acceptance.get('decision') != 'retain_original_no_match':
        raise ValueError('Unsupported acceptance decision')
    expected = {(r['arxiv_id'], r['citation_key']) for r in verified}
    actual = [(r['arxiv_id'], r['citation_key']) for r in acceptance.get('entries', [])]
    if (len(actual) != len(set(actual)) or set(actual) != expected or
            type(acceptance.get('entry_count')) is not int or acceptance['entry_count'] != len(expected)):
        raise ValueError('Acceptance does not cover exactly the verified entries')
    if (acceptance.get('original_manual_sha256') != original_checksum or
            acceptance.get('candidate_pool_sha256') != fingerprint):
        raise ValueError('Acceptance belongs to another manual file or corpus')
    return acceptance


def validate_evidence_cases(cases, holds, originals, references, fingerprint):
    """Each case resolves exactly one member/publication, with its own acceptance."""
    expected = {(r['member'], r['arxiv_id'], r['citation_key']) for r in holds}
    if len(expected) != len(holds):
        raise ValueError('Duplicate outstanding evidence holds')
    covered, results = set(), []
    for case in cases:
        member, publication = case['source_member'], case['publication']
        scoped = [r for r in holds if (r['member'], r['arxiv_id']) == (member, publication)]
        keys = {(member, r['arxiv_id'], r['citation_key']) for r in scoped}
        if not keys or covered & keys:
            raise ValueError('Evidence case outside holds or duplicate case')
        original, _, table = originals[member]
        review = _json(Path(case['evidence_review']))
        if (review['publication'] != publication or review['original_manual_filename'] != original.name
                or review['original_manual_sha256'] != _digest(original)):
            raise ValueError('Verification belongs to another original label file or publication')
        verified = validate_retained_no_match(review, _json(Path(case['exact_recovery'])),
            Path(case['evidence_source_root']), table.to_pylist(), references, scoped)
        if not case.get('acceptance'):
            raise ValueError('A scoped acceptance record is required; a CLI flag is not evidence')
        accepted = validate_acceptance(_json(Path(case['acceptance'])), verified,
            review['original_manual_sha256'], fingerprint)
        results.append(dict(case=case, review=review, verified=verified, acceptance=accepted))
        covered.update(keys)
    if covered != expected:
        raise ValueError('Evidence cases must cover exactly all outstanding evidence holds')
    return results


def export_group_groundtruth(freeze, output, *, evidence_review=None, exact_recovery=None,
                            evidence_source_root=None, accept_retained_no_match=False, acceptance=None,
                            evidence_cases=None,
                            members=4, seed=42):
    freeze, output = Path(freeze), Path(output)
    if output.exists():
        raise FileExistsError(output)
    if output.resolve().is_relative_to(freeze.resolve()) or freeze.resolve().is_relative_to(output.resolve()):
        raise ValueError('Groundtruth output must be separate from frozen inputs')
    manifest = verify_freeze(freeze)
    corpus = freeze / 'inputs'
    cm = _json(corpus / 'corpus_manifest.json')
    holds = _json(corpus / 'manual_evidence_checks.json')
    bib = pq.read_table(corpus / 'm2/bibtex.parquet')
    refs = pq.read_table(corpus / 'm1/references.parquet')
    fingerprint = streaming_pool_fingerprint(bib, refs)
    if fingerprint != manifest['candidate_pool_sha256']:
        raise ValueError('Frozen candidate pool fingerprint differs')
    provenance = pq.read_table(corpus / 'provenance/publication_sources.parquet').to_pylist()
    pubs_by_member = {}
    for row in provenance:
        pubs_by_member.setdefault(row['source_member'], set()).add(row['arxiv_id'])
    if len(pubs_by_member) != members:
        raise ValueError('Unexpected number of source members')
    original_tables, migrations, all_labels = {}, [], []
    owners = {}
    for member, pubs in sorted(pubs_by_member.items()):
        manual_dir = corpus / 'originals' / member / 'Manual'
        paths = sorted(manual_dir.glob('*.parquet'))
        if len(paths) != 1:
            raise ValueError(f'Expected one manual file for {member}')
        original = paths[0]
        plan_path = original.with_suffix('.json')
        plan = _json(plan_path)
        ids = pa.array(sorted(pubs), type=pa.string())
        member_bib = bib.filter(pc.is_in(bib['arxiv_id'], value_set=ids))
        member_refs = refs.filter(pc.is_in(refs['arxiv_id'], value_set=ids))
        source_fp = streaming_pool_fingerprint(member_bib, member_refs)
        if source_fp != plan['candidate_pool_sha256']:
            raise ValueError(f'Cannot reconstruct original member pool: {member}')
        keys = {(r['arxiv_id'], r['citation_key']) for r in member_bib.select(['arxiv_id', 'citation_key']).to_pylist()}
        candidate_ids = {}
        for row in member_refs.select(['arxiv_id', 'ref_arxiv_id']).to_pylist():
            candidate_ids.setdefault(row['arxiv_id'], set()).add(row['ref_arxiv_id'])
        loaded = _load_labels(original, source_fp, keys, candidate_ids)
        assigned = {(a['arxiv_id'], key) for a in plan['manual_assignments'] for key in a['citation_keys']}
        if set(loaded) != assigned:
            raise ValueError(f'Manual labels differ from original assignment: {member}')
        tally = Counter(k[0] for k in loaded)
        if len(tally) < 5 or len(loaded) < 100 or any(n < 20 for n in tally.values()):
            raise ValueError(f'Manual member quota not met: {member}')
        for pub in tally:
            reviewers = {r['reviewer'] for r in loaded.values() if r['arxiv_id'] == pub}
            if len(reviewers) != 1 or pub in owners:
                raise ValueError('Mixed reviewer or overlapping manual publication')
            owners[pub] = next(iter(reviewers))
        table = pq.read_table(original)
        original_tables[member] = (original, plan_path, table)
        all_labels.extend(loaded.values())
        migrations.append(dict(source_member=member, filename=original.name, labels=table.num_rows,
            publications=sorted(tally), source_pool_sha256=source_fp, group_pool_sha256=fingerprint,
            original_sha256=_digest(original), original_plan_sha256=_digest(plan_path),
            rows_preserved=True, reviewer_and_timestamp_preserved=True))
    expected_manual = set(_json(corpus / 'manual_publications.json')['publications'])
    if set(owners) != expected_manual:
        raise ValueError('Manual publication set differs from frozen assignment')
    # A saved invocation may still contain evidence paths from a previous run.
    # With no holds, they are irrelevant: do not even open those files.
    cases = (_json(Path(evidence_cases)) if isinstance(evidence_cases, (str, Path))
             else list(evidence_cases or [])) if holds else []
    if holds and evidence_review is not None:
        if cases or not all((exact_recovery, evidence_source_root)):
            raise ValueError('Use either complete legacy evidence paths or evidence_cases')
        review = _json(Path(evidence_review))
        matching = [member for member, (p, _, _) in original_tables.items()
                    if p.name == review['original_manual_filename']]
        if len(matching) != 1:
            raise ValueError('Evidence original member is ambiguous or missing')
        cases = [dict(source_member=matching[0], publication=review['publication'],
            evidence_review=evidence_review, exact_recovery=exact_recovery,
            evidence_source_root=evidence_source_root, acceptance=acceptance)]
    checked_cases = validate_evidence_cases(cases, holds, original_tables, refs.to_pylist(), fingerprint)
    verified = [row for item in checked_cases for row in item['verified']]

    output.mkdir(parents=True)
    manual_paths = []
    for member, (original, plan_path, table) in original_tables.items():
        copies = output / 'originals' / member
        copies.mkdir(parents=True)
        shutil.copy2(original, copies / original.name)
        shutil.copy2(plan_path, copies / plan_path.name)
        migrated = output / 'manual' / original.name
        migrated.parent.mkdir(exist_ok=True)
        pq.write_table(migrate_manual_table(table, fingerprint, _digest(original)), migrated)
        if not pq.read_table(migrated).equals(table, check_metadata=False):
            raise ValueError('Manual rows changed during migration')
        if pq.read_schema(migrated).metadata[b'candidate_pool_sha256'] != fingerprint.encode('ascii'):
            raise ValueError('Migrated fingerprint did not survive Parquet roundtrip')
        manual_paths.append(migrated)
    case_inventory = []
    for index, item in enumerate(checked_cases):
        case, review = item['case'], item['review']
        evidence = output / 'verification' / f'case-{index:04d}'
        evidence.mkdir(parents=True)
        shutil.copy2(case['evidence_review'], evidence / 'original_recovery_review.json')
        shutil.copy2(case['exact_recovery'], evidence / 'exact_key_recovery.json')
        shutil.copy2(case['acceptance'], evidence / 'acceptance.json')
        for name in review['source_checksums']:
            source = Path(case['evidence_source_root']) / name
            destination = evidence / name
            if not destination.resolve().is_relative_to(evidence.resolve()):
                raise ValueError('Evidence archive path escapes its case directory')
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        _write_json(evidence / 'verification.json', dict(
            schema_version=1, status='accepted_retaining_original_labels',
            source_member=case['source_member'], publication=case['publication'],
            acceptance_record=item['acceptance'], verified_entry_count=len(item['verified']),
            validated_at=datetime.now(timezone.utc).isoformat(),
            candidate_pool_sha256=fingerprint, original_manual_sha256=review['original_manual_sha256'],
            original_reviewer_unchanged=True, no_new_human_annotations_created=True,
            verified_entries=item['verified']))
        relative = evidence.relative_to(output).as_posix()
        case_inventory.append(dict(source_member=case['source_member'], publication=case['publication'],
            original_manual=f"originals/{case['source_member']}/{review['original_manual_filename']}",
            evidence_review=relative + '/original_recovery_review.json',
            exact_recovery=relative + '/exact_key_recovery.json',
            acceptance=relative + '/acceptance.json', evidence_source_root=relative))
    _write_json(output / 'verification/cases.json', dict(schema_version=1, cases=case_inventory))
    _write_json(output / 'manual_migration_receipts.json', migrations)
    pool = build_candidate_pool(bib, refs)
    universe = pq.read_table(corpus / 'm1/papers.parquet', columns=['arxiv_id'])['arxiv_id'].to_pylist()
    result = prepare_groundtruth(pool, publication_universe=universe, manual_paths=manual_paths,
        auto_runs=[freeze / 'auto'], members=members, seed=seed, manual_owners=owners)
    result.report.update(manual_evidence_holds_resolved=len(verified),
                         manual_evidence_unresolved=0, frozen_auto_publications=manifest['selected_publications'])
    write_groundtruth(result, output / 'dataset')
    if result.groundtruth is None:
        raise ValueError(f'Groundtruth blocked: {result.report["issues"]}')
    if len(result.report['auto_publications']) != manifest['selected_publications']:
        raise ValueError('Auto publication set changed during export')
    if set(result.report['auto_publications']) != set(_json(freeze / 'selected_publications.json')):
        raise ValueError('Auto selection identity mismatch')
    splits = result.publication_split.to_pylist()
    summary = dict(schema_version=2, status='ready', members=members, seed=seed,
        evidence_cases_path='verification/cases.json',
        candidate_pool_sha256=fingerprint, frozen_input=str(freeze.resolve()),
        publication_population=len(universe), manual_publications=len(owners), manual_entries=len(all_labels),
        auto_publications=manifest['selected_publications'], auto_entries=manifest['labeled_entries'],
        groundtruth_rows=result.groundtruth.num_rows,
        partition_publications={part: dict(Counter(r['label_pool'] for r in splits if r['partition'] == part))
                                for part in ('train', 'valid', 'test')},
        partition_entries=dict(Counter(result.groundtruth['partition'].to_pylist())),
        verified_retained_manual_entries=len(verified), original_manual_files_unchanged=True,
        limitations=['Auto labels are heuristic silver labels, not human-verified accuracy estimates.',
                     'Auto selection is outcome dependent; excluded entries are not certified negatives.',
                     'Original M2 metadata remains unchanged; recovered source evidence is a sidecar.'])
    # Independent output checks before root _SUCCESS: uniqueness, allowed targets,
    # publication isolation and complete auto coverage are enforced by prepare_groundtruth.
    verify_freeze(freeze)
    for receipt in migrations:
        original = original_tables[receipt['source_member']][0]
        if _digest(original) != receipt['original_sha256']:
            raise ValueError('Original label file changed during export')
    summary['artifact_checksums'] = {p.relative_to(output).as_posix(): _digest(p)
        for p in sorted(output.rglob('*')) if p.is_file()}
    _write_json(output / 'export_manifest.json', summary)
    (output / '_SUCCESS').write_text(_digest(output / 'export_manifest.json') + '\n', encoding='ascii')
    return summary


def verify_group_groundtruth(output):
    from .group_tools import _checked_files
    output = Path(output)
    if not (output / '_SUCCESS').is_file():
        raise ValueError('Group groundtruth export incomplete')
    if (output / '_SUCCESS').read_text().strip() != _digest(output / 'export_manifest.json'):
        raise ValueError('Group export manifest checksum mismatch')
    manifest = _json(output / 'export_manifest.json')
    _checked_files(output, manifest['artifact_checksums'])
    return manifest


def assemble_handoff(export, freeze, output):
    """Reproducibly assemble a new portable release; never edit old releases."""
    export, freeze, output = map(Path, (export, freeze, output))
    if output.exists():
        raise FileExistsError(output)
    if any(output.resolve().is_relative_to(p.resolve()) or p.resolve().is_relative_to(output.resolve())
           for p in (export, freeze)):
        raise ValueError('Portable output must be separate from export and freeze')
    summary = verify_group_groundtruth(export)
    frozen = verify_freeze(freeze)
    if (summary.get('schema_version') != 2 or summary['frozen_input'] != str(freeze.resolve())
            or summary['candidate_pool_sha256'] != frozen['candidate_pool_sha256']):
        raise ValueError('Portable assembly requires a matching version 2 group export')
    corpus = freeze / 'inputs'
    cm = _json(corpus / 'corpus_manifest.json')
    output.mkdir(parents=True)
    support = output / 'e1_handoff'
    support.mkdir()
    shutil.copy2(export / 'dataset/groundtruth.parquet', output / 'groundtruth.parquet')
    for name in ('publication_split.parquet', 'label_audit.parquet', 'validation_report.json'):
        shutil.copy2(export / 'dataset' / name, support / name)
    receipts = _json(export / 'manual_migration_receipts.json')
    for receipt in receipts:
        member, filename = receipt['source_member'], receipt['filename']
        for folder, name in (('manual', filename), ('plans', Path(filename).with_suffix('.json').name)):
            target = support / folder / name
            target.parent.mkdir(exist_ok=True)
            if target.exists():
                raise ValueError('Original member filenames collide in portable release')
            shutil.copy2(export / 'originals' / member / name, target)
    shutil.copy2(export / 'manual_migration_receipts.json', support / 'manual_migration_receipts.json')
    shutil.copytree(export / 'verification', support / 'verification')
    inventory_path = support / 'verification/cases.json'
    inventory = _json(inventory_path)
    for case in inventory['cases']:
        case['original_manual'] = 'e1_handoff/manual/' + Path(case['original_manual']).name
        for field in ('evidence_review', 'exact_recovery', 'acceptance', 'evidence_source_root'):
            case[field] = 'e1_handoff/' + case[field]
    _write_json(inventory_path, inventory)
    provenance = support / 'provenance'
    provenance.mkdir()
    sources = {
        'corpus_manifest': corpus / 'corpus_manifest.json', 'freeze_manifest': freeze / 'freeze_manifest.json',
        'auto_run_config': freeze / 'source_receipts/run_config.json',
        'auto_run_summary': freeze / 'source_receipts/summary.json',
        'selection_ledger': freeze / 'publication_selection.parquet',
        'selected_publications': freeze / 'selected_publications.json',
        'publication_sources': corpus / 'provenance/publication_sources.parquet',
        'manual_evidence_holds': corpus / 'manual_evidence_checks.json',
    }
    artifacts = {'evidence_cases': 'e1_handoff/verification/cases.json'}
    for name, source in sources.items():
        target = provenance / (name + source.suffix)
        shutil.copy2(source, target)
        artifacts[name] = target.relative_to(output).as_posix()
    shutil.copytree(freeze / 'implementation', provenance / 'implementation')
    config = _json(sources['auto_run_config'])
    if config.get('schema_version', 1) >= 3:
        files = {name: (provenance / 'implementation' / name).relative_to(output).as_posix()
                 for name in config['implementation_checksums']}
        dependency_file = provenance / 'matcher_dependencies.json'
        _write_json(dependency_file, dict(schema_version=1, files=files))
        artifacts['matcher_dependencies'] = dependency_file.relative_to(output).as_posix()
        artifacts['matcher_implementation'] = files['matching/auto_matcher.py']
    else:
        artifacts['matcher_implementation'] = (provenance / 'implementation/auto_matcher.py').relative_to(output).as_posix()
    manifest = dict(summary, schema_version=3, scope='portable_group_handoff', release_artifacts=artifacts,
        input_artifacts={name: cm['outputs'][relative] for name, relative in (
            ('bibtex', 'm2/bibtex.parquet'), ('references', 'm1/references.parquet'), ('papers', 'm1/papers.parquet'))})
    manifest.pop('artifact_checksums', None)
    manifest['artifact_checksums'] = {p.relative_to(output).as_posix(): _digest(p)
        for p in output.rglob('*') if p.is_file()}
    _write_json(support / 'manifest.json', manifest)
    (support / '_SUCCESS').write_text(_digest(support / 'manifest.json') + '\n', encoding='ascii')
    try:
        return verify_handoff(output, mode='strict', bibtex=corpus / 'm2/bibtex.parquet',
            references=corpus / 'm1/references.parquet', papers=corpus / 'm1/papers.parquet')
    except BaseException:
        (support / '_SUCCESS').unlink(missing_ok=True)
        raise


def _assemble_cli():
    parser = argparse.ArgumentParser(description='Assemble and strictly verify a portable handoff from a scoped group export')
    parser.add_argument('--export', type=Path, required=True)
    parser.add_argument('--freeze', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(assemble_handoff(args.export, args.freeze, args.out), ensure_ascii=False, indent=2))


def _group_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--freeze')
    parser.add_argument('--out')
    parser.add_argument('--evidence-review')
    parser.add_argument('--exact-recovery')
    parser.add_argument('--evidence-source-root')
    parser.add_argument('--accept-retained-no-match', action='store_true',
                        help='Compatibility flag only; --acceptance is still required')
    parser.add_argument('--acceptance', help='JSON confirmation scoped to actual entries and evidence')
    parser.add_argument('--evidence-cases', type=Path, help='JSON list: one evidence/acceptance case per member/publication')
    parser.add_argument('--members', type=int, default=4)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--verify')
    args = parser.parse_args()
    if args.verify:
        report = verify_group_groundtruth(args.verify)
    else:
        if not all((args.freeze, args.out)):
            parser.error('Missing required input paths')
        report = export_group_groundtruth(args.freeze, args.out, evidence_review=args.evidence_review,
            exact_recovery=args.exact_recovery, evidence_source_root=args.evidence_source_root,
            accept_retained_no_match=args.accept_retained_no_match, acceptance=args.acceptance,
            evidence_cases=args.evidence_cases,
            members=args.members, seed=args.seed)
    print(json.dumps({k: v for k, v in report.items() if k != 'artifact_checksums'}, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------------
# Handoff
# ------------------------------------------------------------------------


def verify_handoff(root, *, mode='strict', bibtex=None, references=None, papers=None):
    if mode not in ('strict', 'integrity'):
        raise ValueError('Verification mode must be strict or integrity')
    root = Path(root).resolve()
    manifest_path = root / 'e1_handoff/manifest.json'
    marker = root / 'e1_handoff/_SUCCESS'
    if not marker.is_file():
        raise ValueError('E1 handoff is incomplete')
    def digest(path):
        with path.open('rb') as handle:
            return hashlib.file_digest(handle, 'sha256').hexdigest()
    if marker.read_text(encoding='ascii').strip() != digest(manifest_path):
        raise ValueError('E1 manifest checksum mismatch')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if {'members', 'groundtruth_rows', 'partition_entries', 'artifact_checksums'} - manifest.keys():
        raise ValueError('Missing required handoff manifest fields')
    for name, expected in manifest['artifact_checksums'].items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f'Missing or unsafe artifact: {name}')
        if digest(path) != expected:
            raise ValueError(f'Checksum mismatch: {name}')
    reader = pq.ParquetFile(root / 'groundtruth.parquet')
    if not reader.schema_arrow.remove_metadata().equals(GROUNDTRUTH_SCHEMA):
        raise ValueError('Unexpected groundtruth schema')
    split = pq.read_table(root / 'e1_handoff/publication_split.parquet').to_pylist()
    if mode == 'strict' and any(r.get('partition') not in ('train', 'valid', 'test') for r in split):
        raise ValueError('Invalid partition enum')
    if mode == 'strict' and any(r.get('label_pool') not in ('manual', 'auto') for r in split):
        raise ValueError('Invalid label_pool enum')
    assignments = {row['arxiv_id']: row for row in split}
    if len(assignments) != len(split):
        raise ValueError('Duplicate publication in split')
    seen = set()
    counts, partitions = Counter(), Counter()
    manual_decisions = {}
    manual = {r['arxiv_id'] for r in split if r['label_pool'] == 'manual'}
    for batch in reader.iter_batches(batch_size=32768):
        for row in batch.to_pylist():
            pub = row['arxiv_id']
            key = pub, row['citation_key']
            if key in seen or not key[0] or not key[1]:
                raise ValueError('Invalid or duplicate groundtruth key')
            if row['groundtruth_arxiv_id'] is not None and not row['groundtruth_arxiv_id'].strip():
                raise ValueError('Groundtruth target must be null or a nonempty ID')
            seen.add(key)
            if pub not in assignments or row['partition'] != assignments[pub]['partition']:
                raise ValueError('Publication appears outside its assigned partition')
            counts[pub] += 1
            partitions[row['partition']] += 1
            if pub in manual:
                manual_decisions[key] = row['groundtruth_arxiv_id']
    if len(seen) != manifest['groundtruth_rows'] or set(counts) != set(assignments):
        raise ValueError('Groundtruth coverage differs from manifest')
    for pub, row in assignments.items():
        if counts[pub] != row['labeled_entries']:
            raise ValueError('Publication label count differs')
        if row['label_pool'] == 'auto' and counts[pub] != row['bibtex_entries']:
            raise ValueError('Auto publication is incomplete')
    originals = {}
    for path in sorted((root / 'e1_handoff/manual').glob('*.parquet')):
        for row in pq.read_table(path).to_pylist():
            key = row['arxiv_id'], row['citation_key']
            if key in originals:
                raise ValueError('Overlapping original manual labels')
            originals[key] = row['groundtruth_arxiv_id']
    if originals != manual_decisions:
        raise ValueError('Manual decisions changed in groundtruth')
    members = manifest['members']
    for partition in ('valid', 'test'):
        tally = Counter(row['label_pool'] for row in split if row['partition'] == partition)
        if tally != Counter(manual=members, auto=members):
            raise ValueError('Split quota differs from the agreed group size')
    if dict(partitions) != manifest['partition_entries']:
        raise ValueError('Partition entry totals differ')
    result = dict(status='passed', mode=mode, groundtruth_rows=len(seen),
                manual_rows=len(originals), publications=len(assignments),
                partition_entries=dict(partitions), checksummed_files=len(manifest['artifact_checksums']))
    if mode == 'strict':
        result.update(_verify_release(root, manifest, split, counts, seen,
                                     bibtex=bibtex, references=references, papers=papers))
    elif any(p is not None for p in (bibtex, references, papers)):
        raise ValueError('Corpus verification requires strict mode')
    return result


def _verify_release(root, manifest, split, counts, keys, *, bibtex, references, papers):
    required = {'members', 'seed', 'publication_population', 'manual_publications', 'manual_entries',
        'auto_publications', 'auto_entries', 'groundtruth_rows', 'partition_publications',
        'partition_entries', 'candidate_pool_sha256', 'artifact_checksums'}
    if required - manifest.keys():
        raise ValueError('Missing required release manifest fields')
    members, population = manifest['members'], manifest['publication_population']
    if type(members) is not int or members < 1 or type(population) is not int or population < len(split):
        raise ValueError('Invalid group size or publication population')
    if type(manifest['seed']) is not int:
        raise ValueError('Invalid split seed')
    if any(r['partition'] not in ('train', 'valid', 'test') for r in split):
        raise ValueError('Invalid partition enum')
    if any(r['label_pool'] not in ('manual', 'auto') for r in split):
        raise ValueError('Invalid label_pool enum')
    manual = {r['arxiv_id'] for r in split if r['label_pool'] == 'manual'}
    auto = {r['arxiv_id'] for r in split if r['label_pool'] == 'auto'}
    if len(manual) < 5 * members or any(counts[p] < 20 for p in manual):
        raise ValueError('Manual publication/20-entry quota not met')
    manual_count = sum(counts[p] for p in manual)
    if manual_count < 100 * members:
        raise ValueError('Manual entry quota not met')
    required_auto = max(2 * members, (population - len(manual) + 9) // 10)
    if len(auto) < required_auto:
        raise ValueError('Auto publication quota not met')
    totals = dict(manual_publications=len(manual), manual_entries=manual_count,
                  auto_publications=len(auto), auto_entries=sum(counts[p] for p in auto))
    if any(manifest[k] != v for k, v in totals.items()):
        raise ValueError('Per-pool totals differ from release manifest')
    partition_pubs = {part: dict(Counter(r['label_pool'] for r in split if r['partition'] == part))
                      for part in ('train', 'valid', 'test')}
    # Zero-valued pools may be omitted by Counter, normalize the comparison.
    for part in partition_pubs:
        if Counter(partition_pubs[part]) != Counter(manifest['partition_publications'].get(part, {})):
            raise ValueError('Partition publication totals differ')
    expected_split = split_publications(manual, auto, members=members, seed=manifest['seed'])
    if any(expected_split[r['arxiv_id']] != r['partition'] for r in split):
        raise ValueError('Split does not reproduce the pinned seed/ID rule')
    checksums = manifest['artifact_checksums']
    required_files = {'groundtruth.parquet', 'e1_handoff/publication_split.parquet',
        'e1_handoff/label_audit.parquet', 'e1_handoff/validation_report.json',
        'e1_handoff/manual_migration_receipts.json'}
    if required_files - checksums.keys():
        raise ValueError('Required release files missing checksum coverage')
    receipts = _json(root / 'e1_handoff/manual_migration_receipts.json')
    receipt_fields = {'filename', 'original_sha256', 'original_plan_sha256', 'source_pool_sha256',
                      'group_pool_sha256', 'labels', 'publications'}
    if not isinstance(receipts, list) or any(receipt_fields - r.keys() for r in receipts):
        raise ValueError('Missing required member receipt fields')
    receipt_by_file = {r['filename']: r for r in receipts}
    paths = sorted((root / 'e1_handoff/manual').glob('*.parquet'))
    if len(paths) != members or len(receipts) != members or len(receipt_by_file) != members:
        raise ValueError('Missing or duplicate member migration receipt')
    owner_pubs, owner_entries, assigned_keys = {}, Counter(), set()
    original_rows = []
    owners = {r['arxiv_id']: r.get('owner') for r in split if r['label_pool'] == 'manual'}
    for path in paths:
        plan_path = root / 'e1_handoff/plans' / (path.stem + '.json')
        required_files.update((path.relative_to(root).as_posix(), plan_path.relative_to(root).as_posix()))
        if not plan_path.is_file() or path.name not in receipt_by_file:
            raise ValueError('Missing original manual plan or receipt')
        plan, receipt = _json(plan_path), receipt_by_file[path.name]
        table = pq.read_table(path)
        rows = table.to_pylist()
        if (receipt['original_sha256'] != _digest(path) or receipt['original_plan_sha256'] != _digest(plan_path)
                or receipt['group_pool_sha256'] != manifest['candidate_pool_sha256']):
            raise ValueError('Original manual/plan receipt mismatch')
        if (table.schema.metadata or {}).get(b'candidate_pool_sha256') != plan['candidate_pool_sha256'].encode('ascii'):
            raise ValueError('Original manual snapshot differs from plan')
        if receipt['source_pool_sha256'] != plan['candidate_pool_sha256'] or receipt['labels'] != len(rows):
            raise ValueError('Source fingerprint or label count differs from receipt')
        assignments = plan['manual_assignments']
        wanted = [(a['arxiv_id'], key) for a in assignments for key in a['citation_keys']]
        actual = [(r['arxiv_id'], r['citation_key']) for r in rows]
        if len(set(wanted)) != len(wanted) or len(set(actual)) != len(actual) or set(wanted) != set(actual):
            raise ValueError('Manual keys differ from original plan')
        if assigned_keys & set(actual):
            raise ValueError('Manual plans overlap')
        assigned_keys.update(actual)
        pub_counts = Counter(r['arxiv_id'] for r in rows)
        if sorted(pub_counts) != sorted(receipt['publications']):
            raise ValueError('Manual publication receipt differs')
        if any(a.get('owner') != plan.get('member') for a in assignments):
            raise ValueError('Plan owner differs from member identity')
        for row in rows:
            pub, owner = row['arxiv_id'], row.get('reviewer')
            if not owner or owners.get(pub) != owner:
                raise ValueError('Manual reviewer differs from publication owner')
            if row['label_status'] not in ('matched', 'no_match') or ((row['label_status'] == 'matched') != (row['groundtruth_arxiv_id'] is not None)):
                raise ValueError('Invalid original manual label status/target')
            owner_pubs.setdefault(owner, set()).add(pub)
            owner_entries[owner] += 1
        original_rows.extend(rows)
    if (len(owner_pubs) != members or any(len(pubs) < 5 for pubs in owner_pubs.values())
            or any(n < 100 for n in owner_entries.values())):
        raise ValueError('Per-reviewer manual quota not met')
    if assigned_keys != {key for key in keys if key[0] in manual}:
        raise ValueError('Original plan coverage differs from groundtruth')
    if required_files - checksums.keys():
        raise ValueError('Required release files missing checksum coverage')
    result = dict(release_quota_passed=True, required_auto_publications=required_auto,
                  manual_owners={owner: dict(publications=len(pubs), entries=owner_entries[owner])
                                 for owner, pubs in sorted(owner_pubs.items())},
                  corpus_validation='not_requested')
    result.update(_verify_label_audit(root, manual, original_rows))
    result.update(_verify_release_artifacts(root, manifest, manual, auto, counts, original_rows))
    provided = [p is not None for p in (bibtex, references, papers)]
    if any(provided):
        if not all(provided):
            raise ValueError('Deep verification needs bibtex, references and papers together')
        result.update(_verify_corpus(root, manifest, split, keys, Path(bibtex), Path(references), Path(papers)))
    return result


def _verify_label_audit(root, manual, original_rows):
    expected = {}
    for batch in pq.ParquetFile(root / 'groundtruth.parquet').iter_batches(batch_size=32768):
        expected.update(((r['arxiv_id'], r['citation_key']), r['groundtruth_arxiv_id']) for r in batch.to_pylist())
    reader = pq.ParquetFile(root / 'e1_handoff/label_audit.parquet')
    if not reader.schema_arrow.remove_metadata().equals(AUDIT_SCHEMA):
        raise ValueError('Unexpected label audit schema')
    original_reviewers = {(r['arxiv_id'], r['citation_key']): r['reviewer'] for r in original_rows}
    terminal, rows = set(), 0
    for batch in reader.iter_batches(batch_size=32768):
        for row in batch.to_pylist():
            rows += 1
            key = row['arxiv_id'], row['citation_key']
            kind, status = row['source_kind'], row['label_status']
            if key not in expected or kind not in ('manual', 'auto', 'auto_review'):
                raise ValueError('Invalid label audit key or source kind')
            if (kind == 'manual') != (key[0] in manual):
                raise ValueError('Audit source pool differs from split')
            if kind == 'manual' and row['reviewer'] != original_reviewers[key]:
                raise ValueError('Audit reviewer differs from original manual author')
            if status == 'needs_review' and kind == 'auto':
                continue
            if status not in ('matched', 'no_match') or row['groundtruth_arxiv_id'] != expected[key]:
                raise ValueError('Audit decision differs from final groundtruth')
            if (status == 'matched') != (row['groundtruth_arxiv_id'] is not None):
                raise ValueError('Audit status differs from target nullability')
            terminal.add(key)
    if terminal != expected.keys():
        raise ValueError('Audit lacks a resolved decision for some groundtruth keys')
    return dict(label_audit_rows_checked=rows, label_audit_decisions_passed=True)


def _verify_release_artifacts(root, manifest, manual, auto, counts, original_rows):
    names = manifest.get('release_artifacts', {})
    required = {'corpus_manifest', 'freeze_manifest', 'auto_run_config', 'auto_run_summary',
                'selection_ledger', 'selected_publications', 'publication_sources', 'manual_evidence_holds',
                'matcher_implementation'}
    if required - names.keys():
        raise ValueError('Missing pinned release provenance artifacts')
    paths = {}
    for name, relative in names.items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or relative not in manifest['artifact_checksums']:
            raise ValueError('Release artifact lacks safe checksum coverage')
        paths[name] = path
    corpus = _json(paths['corpus_manifest'])
    freeze = _json(paths['freeze_manifest'])
    run = _json(paths['auto_run_summary'])
    config = _json(paths['auto_run_config'])
    fingerprint = manifest['candidate_pool_sha256']
    if any(value.get('candidate_pool_sha256') != fingerprint for value in (corpus, freeze, run)):
        raise ValueError('Pinned release snapshots differ')
    if config['policy'] != run['policy'] or freeze['policy'] != run['policy']:
        raise ValueError('Pinned matcher policies differ')
    if _digest(paths['matcher_implementation']) != config.get('matcher_implementation_sha256'):
        raise ValueError('Original matcher source does not match the auto run receipt')
    if config.get('schema_version', 1) >= 3:
        if 'matcher_dependencies' not in paths:
            raise ValueError('Missing matcher dependency source inventory')
        sources = _json(paths['matcher_dependencies'])
        if sources.get('schema_version') != 1 or set(sources.get('files', {})) != set(config['implementation_checksums']):
            raise ValueError('Matcher dependency inventory differs from run receipt')
        for name, relative in sources['files'].items():
            if relative not in manifest['artifact_checksums'] or _digest(root / relative) != config['implementation_checksums'][name]:
                raise ValueError('Archived matcher dependency lacks matching checksum coverage')
    if (freeze['selected_publications'] != len(auto) or
            freeze['labeled_entries'] != sum(counts[p] for p in auto)):
        raise ValueError('Freeze totals differ from delivered auto labels')
    selection = pq.read_table(paths['selection_ledger']).to_pylist()
    selected = [r['arxiv_id'] for r in selection if r['selected']]
    selected_list = _json(paths['selected_publications'])
    if (len({r['arxiv_id'] for r in selection}) != len(selection) or len(selected) != len(auto)
            or set(selected) != auto or len(selected_list) != len(auto) or set(selected_list) != auto):
        raise ValueError('Frozen selection ledger differs from final auto publications')
    for row in selection:
        if row['selected'] and (row['arxiv_id'] in manual or row['needs_review'] or
                row['insufficient_evidence_entries'] or row['bibtex_entries'] != counts[row['arxiv_id']]):
            raise ValueError('Frozen selection violates release eligibility')
    provenance = pq.read_table(paths['publication_sources']).to_pylist()
    pubs = {r['arxiv_id'] for r in provenance}
    if len(pubs) != len(provenance) or len(pubs) != manifest['publication_population']:
        raise ValueError('Publication provenance does not cover the pinned corpus')
    if not manual | auto <= pubs:
        raise ValueError('Delivered publication outside source provenance')
    if {r['arxiv_id'] for r in selection} != pubs:
        raise ValueError('Selection ledger does not account for the whole corpus')
    input_artifacts = manifest.get('input_artifacts', {})
    for name, relative in (('bibtex', 'm2/bibtex.parquet'), ('references', 'm1/references.parquet'),
                           ('papers', 'm1/papers.parquet')):
        if input_artifacts.get(name, {}).get('sha256') != corpus['outputs'][relative]['sha256']:
            raise ValueError('Merged input checksums differ from corpus receipt')
    for name in ('bibtex', 'references'):
        if input_artifacts[name]['sha256'] not in config.get('input_checksums', {}).values():
            raise ValueError('Original auto run does not bind the pinned merged inputs')
    holds = _json(paths['manual_evidence_holds'])
    if 'evidence_cases' in paths:
        verified = _verify_portable_cases(root, manifest, holds)
    elif holds:
        evidence_names = {'evidence_review', 'exact_recovery', 'acceptance'}
        if evidence_names - paths.keys():
            raise ValueError('Missing evidence for retained manual decisions')
        review = _json(paths['evidence_review'])
        source_root = paths['evidence_review'].parent
        for archive in review['source_checksums']:
            path = (source_root / archive).resolve()
            if not path.is_relative_to(root) or path.relative_to(root).as_posix() not in manifest['artifact_checksums']:
                raise ValueError('Evidence source archive lacks checksum coverage')
        original = root / 'e1_handoff/manual' / review['original_manual_filename']
        if _digest(original) != review['original_manual_sha256']:
            raise ValueError('Retained evidence belongs to another original manual file')
        verified = validate_retained_no_match(review, _json(paths['exact_recovery']),
            source_root, original_rows, review['candidate_references'], holds)
        validate_acceptance(_json(paths['acceptance']), verified, review['original_manual_sha256'], fingerprint)
    else:
        verified = []
    return dict(pinned_provenance_passed=True, retained_manual_evidence_verified=len(verified),
        implementation_verification='dependency_sources_v1' if config.get('schema_version', 1) >= 3 else 'legacy_matcher_only')


def _verify_portable_cases(root, manifest, holds, references=None):
    """Versioned case inventory, scoped to member + publication + held keys."""
    checksums = manifest['artifact_checksums']
    def covered(relative):
        path = (root / relative).resolve()
        if relative not in checksums or not path.is_relative_to(root) or not path.is_file():
            raise ValueError('Evidence case artifact lacks safe checksum coverage')
        return path
    inventory = _json(covered(manifest['release_artifacts']['evidence_cases']))
    if inventory.get('schema_version') != 1 or not isinstance(inventory.get('cases'), list):
        raise ValueError('Unsupported evidence case inventory version')
    provenance = pq.read_table(covered(manifest['release_artifacts']['publication_sources'])).to_pylist()
    members = {r['arxiv_id']: r['source_member'] for r in provenance}
    receipts = _json(covered('e1_handoff/manual_migration_receipts.json'))
    original_members = {r['filename']: r.get('source_member') for r in receipts}
    for hold in holds:
        if members.get(hold['arxiv_id']) != hold['member']:
            raise ValueError('Held entry member differs from publication provenance')
    originals, cases, self_references = {}, [], []
    for item in inventory['cases']:
        member, pub = item['source_member'], item['publication']
        original = covered(item['original_manual'])
        if (item['original_manual'] != 'e1_handoff/manual/' + original.name
                or members.get(pub) != member or original_members.get(original.name) != member):
            raise ValueError('Evidence case member/original identity mismatch')
        review_path = covered(item['evidence_review'])
        review = _json(review_path)
        source_root = (root / item['evidence_source_root']).resolve()
        if not source_root.is_relative_to(root):
            raise ValueError('Unsafe evidence case source root')
        for archive in review['source_checksums']:
            path = (source_root / archive).resolve()
            if not path.is_relative_to(root):
                raise ValueError('Unsafe evidence source archive')
            covered(path.relative_to(root).as_posix())
        originals[member] = (original, None, pq.read_table(original))
        cases.append(dict(source_member=member, publication=pub, evidence_review=review_path,
            exact_recovery=covered(item['exact_recovery']), acceptance=covered(item['acceptance']),
            evidence_source_root=source_root))
        self_references.extend(review['candidate_references'])
    checked = validate_evidence_cases(cases, holds, originals,
        references if references is not None else self_references, manifest['candidate_pool_sha256'])
    return [row for item in checked for row in item['verified']]


def _verify_corpus(root, manifest, split, keys, bibtex, references, papers):
    pinned = manifest.get('input_artifacts', {})
    for name, path in (('bibtex', bibtex), ('references', references), ('papers', papers)):
        if name not in pinned or _digest(path) != pinned[name]['sha256']:
            raise ValueError(f'External corpus checksum mismatch: {name}')
    bib, refs = pq.read_table(bibtex), pq.read_table(references)
    if streaming_pool_fingerprint(bib, refs) != manifest['candidate_pool_sha256']:
        raise ValueError('External logical candidate pool differs from release')
    bib_keys = set()
    for batch in bib.select(['arxiv_id', 'citation_key']).to_batches(max_chunksize=32768):
        bib_keys.update((r['arxiv_id'], r['citation_key']) for r in batch.to_pylist())
    if not keys <= bib_keys:
        raise ValueError('Groundtruth key not present in real BibTeX')
    candidates = {}
    for row in refs.select(['arxiv_id', 'ref_arxiv_id']).to_pylist():
        if row['ref_arxiv_id']:
            candidates.setdefault(row['arxiv_id'], set()).add(row['ref_arxiv_id'])
    auto = {r['arxiv_id'] for r in split if r['label_pool'] == 'auto'}
    if {k for k in keys if k[0] in auto} != {k for k in bib_keys if k[0] in auto}:
        raise ValueError('Auto publications do not cover exactly their BibTeX keys')
    train_pairs = 0
    for batch in pq.ParquetFile(root / 'groundtruth.parquet').iter_batches(batch_size=32768):
        for row in batch.to_pylist():
            target = row['groundtruth_arxiv_id']
            if target is not None and target not in candidates.get(row['arxiv_id'], set()):
                raise ValueError('Groundtruth target not in same-publication real references')
            if row['partition'] == 'train':
                train_pairs += len(candidates.get(row['arxiv_id'], ()))
    artifacts = manifest.get('release_artifacts', {})
    evidence_path = artifacts.get('evidence_review')
    if artifacts.get('evidence_cases'):
        _verify_portable_cases(root, manifest, _json(root / artifacts['manual_evidence_holds']),
                              refs.to_pylist())
    elif evidence_path:
        review = _json(root / evidence_path)
        actual = [r for r in refs.to_pylist() if r['arxiv_id'] == review['publication']]
        if sorted(actual, key=lambda r: r['ref_arxiv_id']) != sorted(review['candidate_references'], key=lambda r: r['ref_arxiv_id']):
            raise ValueError('Retained manual evidence candidates differ from real corpus')
    universe = pq.read_table(papers, columns=['arxiv_id'])['arxiv_id'].to_pylist()
    if len(set(universe)) != len(universe) or len(universe) != manifest['publication_population']:
        raise ValueError('Real paper universe differs from release population')
    if not {r['arxiv_id'] for r in split} <= set(universe):
        raise ValueError('Split publication not present in real paper universe')
    selected = {r['arxiv_id'] for r in split}
    pub_counts = Counter(pub for pub, key in bib_keys)
    pairs = sum(n * len(candidates.get(pub, ())) for pub, n in pub_counts.items() if pub in selected)
    return dict(corpus_validation='passed', real_bibtex_keys=len(bib_keys),
                candidate_pairs_for_selected_publications=pairs, labeled_training_pairs=train_pairs,
                same_publication_targets_checked=True, exact_auto_key_coverage_checked=True)


def _handoff_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify', required=True, help='Delivery root, e.g. runtime/matching')
    parser.add_argument('--mode', choices=['strict', 'integrity'], default='strict')
    parser.add_argument('--bibtex', type=Path)
    parser.add_argument('--references', type=Path)
    parser.add_argument('--papers', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify_handoff(args.verify, mode=args.mode, bibtex=args.bibtex,
        references=args.references, papers=args.papers), ensure_ascii=False, indent=2))


def fetch_handoff(locator, output, *, archive=None, url=None):
    """Load an external pinned ZIP into a new local directory, then verify it."""
    from pathlib import PurePosixPath
    from urllib.parse import urlparse
    from urllib.request import urlopen
    locator = _json(Path(locator))
    output = Path(output)
    if output.exists():
        raise FileExistsError(output)
    if archive is not None and url is not None:
        raise ValueError('Use either --archive or --url')
    url = url if url is not None else locator.get('download_url')
    if archive is None and (not url or urlparse(url).scheme != 'https'):
        raise ValueError('Release is not published yet; supply --archive or an approved immutable HTTPS --url')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.e1-fetch-', dir=output.parent) as work:
        work = Path(work)
        if archive is None:
            archive = work / 'handoff.zip'
            with urlopen(url, timeout=60) as response, archive.open('xb') as handle:
                if urlparse(response.geturl()).scheme != 'https':
                    raise ValueError('Release download redirected outside HTTPS')
                shutil.copyfileobj(response, handle)
        archive = Path(archive)
        if _digest(archive) != locator['archive_sha256']:
            raise ValueError('Release archive checksum mismatch')
        staging = work / 'payload'
        staging.mkdir()
        seen = set()
        with zipfile.ZipFile(archive) as package:
            for item in package.infolist():
                name = item.filename
                relative = PurePosixPath(name)
                if (not name or '\\' in name or ':' in name or relative.is_absolute()
                        or '..' in relative.parts or name in seen
                        or (item.external_attr >> 16) & 0o170000 == 0o120000):
                    raise ValueError('Unsafe or duplicate release archive path')
                seen.add(name)
                target = staging.joinpath(*relative.parts)
                if not target.resolve().is_relative_to(staging.resolve()):
                    raise ValueError('Release path escapes output directory')
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(item) as reader, target.open('xb') as writer:
                        shutil.copyfileobj(reader, writer)
        if _digest(staging / 'e1_handoff/manifest.json') != locator['handoff_manifest_sha256']:
            raise ValueError('Release manifest differs from locator')
        report = verify_handoff(staging, mode='strict')
        staging.rename(output)
    return dict(report, release_id=locator['release_id'], archive_sha256=locator['archive_sha256'])


def _fetch_cli():
    parser = argparse.ArgumentParser(description='Fetch and verify an external E1 handoff; no data is tracked in Git')
    parser.add_argument('--locator', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--url')
    args = parser.parse_args()
    print(json.dumps(fetch_handoff(args.locator, args.out, archive=args.archive, url=args.url),
                     ensure_ascii=False, indent=2))


def main():
    import sys
    commands = {'group': _group_cli, 'verify-handoff': _handoff_cli, 'fetch-handoff': _fetch_cli,
                'assemble-handoff': _assemble_cli}
    if len(sys.argv) > 1 and sys.argv[1] in commands:
        command = sys.argv.pop(1)
        return commands[command]()
    if len(sys.argv) > 1 and sys.argv[1] in ('-h', '--help'):
        print('Additional commands: group, verify-handoff, fetch-handoff, assemble-handoff')
    return _groundtruth_cli()


if __name__ == '__main__':
    main()
