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

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .auto_matcher import AUTO_LABEL_SCHEMA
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
    if not (directory / '_SUCCESS').is_file():
        raise ValueError(f'Auto output chưa hoàn tất: {directory}')
    report = json.loads((directory / 'summary.json').read_text(encoding='utf-8'))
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


def export_group_groundtruth(freeze, output, *, evidence_review, exact_recovery,
                            evidence_source_root, accept_retained_no_match=False, members=4, seed=42):
    freeze, output = Path(freeze), Path(output)
    source_root = Path(evidence_source_root)
    if output.exists():
        raise FileExistsError(output)
    if output.resolve().is_relative_to(freeze.resolve()) or freeze.resolve().is_relative_to(output.resolve()):
        raise ValueError('Groundtruth output must be separate from frozen inputs')
    manifest = verify_freeze(freeze)
    corpus = freeze / 'inputs'
    cm = _json(corpus / 'corpus_manifest.json')
    review = _json(Path(evidence_review))
    exact = _json(Path(exact_recovery))
    holds = _json(corpus / 'manual_evidence_checks.json')
    if holds and not accept_retained_no_match:
        raise ValueError('Retaining original held labels requires explicit acceptance')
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
    verified = validate_retained_no_match(review, exact, source_root, all_labels, refs.to_pylist(), holds)
    evidence_original = next(p for p, _, _ in original_tables.values() if p.name == review['original_manual_filename'])
    if _digest(evidence_original) != review['original_manual_sha256']:
        raise ValueError('Verification belongs to another original label file')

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
    evidence = output / 'verification'
    evidence.mkdir()
    shutil.copy2(evidence_review, evidence / 'original_recovery_review.json')
    shutil.copy2(exact_recovery, evidence / 'exact_key_recovery.json')
    for name in review['source_checksums']:
        shutil.copy2(source_root / name, evidence / name)
    accepted = dict(schema_version=1, status='accepted_retaining_original_labels',
        accepted_at=datetime.now(timezone.utc).isoformat(),
        acceptance='User explicitly instructed retaining all five original labels and continuing group groundtruth export.',
        verification_method='Code reproduced canonical keys, source spans and candidate snapshot; bibliographic comparison accepted by user.',
        candidate_pool_sha256=fingerprint, original_manual_sha256=review['original_manual_sha256'],
        original_reviewer_unchanged=True, no_new_human_annotations_created=True,
        verified_entries=[dict(r, human_confirmation_pending=False) for r in verified])
    _write_json(evidence / 'bui_tan_kien_verification.json', accepted)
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
    summary = dict(schema_version=1, status='ready', members=members, seed=seed,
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


def _group_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--freeze')
    parser.add_argument('--out')
    parser.add_argument('--evidence-review')
    parser.add_argument('--exact-recovery')
    parser.add_argument('--evidence-source-root')
    parser.add_argument('--accept-retained-no-match', action='store_true')
    parser.add_argument('--members', type=int, default=4)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--verify')
    args = parser.parse_args()
    if args.verify:
        report = verify_group_groundtruth(args.verify)
    else:
        if not all((args.freeze, args.out, args.evidence_review, args.exact_recovery, args.evidence_source_root)):
            parser.error('Missing required input paths')
        report = export_group_groundtruth(args.freeze, args.out, evidence_review=args.evidence_review,
            exact_recovery=args.exact_recovery, evidence_source_root=args.evidence_source_root,
            accept_retained_no_match=args.accept_retained_no_match, members=args.members, seed=args.seed)
    print(json.dumps({k: v for k, v in report.items() if k != 'artifact_checksums'}, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------------
# Handoff
# ------------------------------------------------------------------------


def verify_handoff(root):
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
    return dict(status='passed', groundtruth_rows=len(seen),
                manual_rows=len(originals), publications=len(assignments),
                partition_entries=dict(partitions), checksummed_files=len(manifest['artifact_checksums']))


def _handoff_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify', required=True, help='Delivery root, e.g. runtime/matching')
    args = parser.parse_args()
    print(json.dumps(verify_handoff(args.verify), ensure_ascii=False, indent=2))


def main():
    import sys
    commands = {'group': _group_cli, 'verify-handoff': _handoff_cli}
    if len(sys.argv) > 1 and sys.argv[1] in commands:
        command = sys.argv.pop(1)
        return commands[command]()
    if len(sys.argv) > 1 and sys.argv[1] in ('-h', '--help'):
        print('Additional commands: group, verify-handoff')
    return _groundtruth_cli()


if __name__ == '__main__':
    main()
