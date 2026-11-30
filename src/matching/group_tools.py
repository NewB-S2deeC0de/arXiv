"""Group input provenance and checksum-verifiable auto selection snapshots."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
import argparse
import gc
import hashlib
import json
import re
import shutil

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .candidate_pool import (
    BIB_FIELDS,
    REF_FIELDS,
    build_candidate_pool,
    pool_fingerprint,
    streaming_pool_fingerprint,
    _project,
)
from .labeling import _load_labels


# ------------------------------------------------------------------------
# Group inputs
# ------------------------------------------------------------------------


TABLES = {
    'papers': ('M1/papers.parquet', ('arxiv_id',)),
    'references': ('M1/references.parquet', ('arxiv_id', 'ref_arxiv_id')),
    'reference_snapshots': ('M1/reference_snapshots.parquet', ('arxiv_id', 'version', 'scope')),
    'bibtex': ('M2/bibtex.parquet', ('arxiv_id', 'citation_key')),
}


def _json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _digest(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _check_keys(table, keys):
    if set(keys) - set(table.column_names):
        raise ValueError(f'Missing identity columns: {keys}')
    seen = set()
    for batch in table.select(list(keys)).to_batches(max_chunksize=8192):
        for row in batch.to_pylist():
            key = tuple(row[k] for k in keys)
            if any(v is None or isinstance(v, str) and (not v or v != v.strip()) for v in key):
                raise ValueError(f'Invalid identity: {key}')
            if key in seen:
                raise ValueError(f'Duplicate identity: {key}')
            seen.add(key)


def build_group_inputs(sources, output, *, log=None):
    """Reject overlap/schema/key changes; publish _SUCCESS only after validation.

    sources is a list of dicts: member, root, manual_plan, manual_labels. root
    contains the member's M1/ and M2/. Optional drive_ids are only provenance.
    """
    if not sources or len({s['member'] for s in sources}) != len(sources):
        raise ValueError('Expected distinct nonempty source members')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]+', s['member']) for s in sources):
        raise ValueError('Unsafe member ID')
    output = Path(output)
    roots = [Path(s['root']).resolve() for s in sources]
    if any(output.resolve() == r or output.resolve().is_relative_to(r) for r in roots):
        raise ValueError('Output must be separate from original input directories')
    output.mkdir(parents=True, exist_ok=False)
    tables = {name: [] for name in TABLES}
    owners, manual_owners, quality_rows = {}, {}, []
    receipts, source_reports, manual_checks = [], [], []
    combined_processed = {}

    for source in sorted(sources, key=lambda s: s['member']):
        member, root = source['member'], Path(source['root'])
        if log:
            log(f'Verifying source: {member}')
        local = {name: pq.ParquetFile(root / rel).read().replace_schema_metadata(None)
                 for name, (rel, _) in TABLES.items()}
        for name, (_, keys) in TABLES.items():
            _check_keys(local[name], keys)
            if tables[name] and local[name].schema != tables[name][0].schema:
                raise ValueError(f'Schema differs across members: {member}/{name}')
        universe = set(local['papers']['arxiv_id'].to_pylist())
        if not universe:
            raise ValueError(f'Empty member corpus: {member}')
        overlap = universe & set(owners)
        if overlap:
            raise ValueError(f'Publication assigned to multiple members: {sorted(overlap)[:3]}')
        for name, table in local.items():
            if set(table['arxiv_id'].to_pylist()) - universe:
                raise ValueError(f'Publication outside member corpus: {member}/{name}')
        m1 = _json(root / 'M1/manifest.json')
        for name in ('papers', 'references', 'reference_snapshots'):
            rel = TABLES[name][0]
            if m1.get('checksums', {}).get(Path(rel).name) != _digest(root / rel):
                raise ValueError(f'M1 checksum mismatch: {member}/{rel}')
        checkpoint = _json(root / 'M2/checkpoint.json')
        processed = checkpoint['processed']
        if set(processed) != universe:
            raise ValueError(f'M1 and checkpoint publication IDs differ: {member}')
        m2_manifest = None
        if (root / 'M2/manifest.json').is_file():
            m2_manifest = _json(root / 'M2/manifest.json')
            expected_bib = m2_manifest.get('outputs', {}).get('bibtex', {}).get('sha256')
            if expected_bib != _digest(root / 'M2/bibtex.parquet'):
                raise ValueError(f'M2 BibTeX checksum mismatch: {member}')
            if not m2_manifest.get('validation', {}).get('ok'):
                raise ValueError(f'M2 manifest validation not OK: {member}')
            per_publication = m2_manifest.get('input_fingerprints')
            if per_publication is not None and (set(per_publication) != set(processed)
                    or any(per_publication[pub] != processed[pub].get('input_fingerprint')
                           for pub in processed)):
                raise ValueError(f'M2 manifest and checkpoint input fingerprints differ: {member}')

        # Both current exporters hash JSON(sorted(publication IDs)). These are
        # population fingerprints, NOT source-byte or parser-policy fingerprints.
        m1_population = m1.get('input_fingerprint')
        m2_population = (m2_manifest or {}).get('fingerprints', {}).get('input')
        contract1 = m1.get('input_fingerprint_contract', 'sorted_publication_ids_json_v1')
        contract2 = (m2_manifest or {}).get('input_fingerprint_contract', 'sorted_publication_ids_json_v1')
        comparable = contract1 == contract2 == 'sorted_publication_ids_json_v1'
        if comparable and m1_population and m2_population and m1_population != m2_population:
            raise ValueError(f'M1/M2 input fingerprint mismatch: {member}')
        population_digest = hashlib.sha256(json.dumps(sorted(universe)).encode()).hexdigest()
        if comparable and any(value and value != population_digest
                              for value in (m1_population, m2_population)):
            raise ValueError(f'Input fingerprint does not describe publication IDs: {member}')
        limitations = []
        if m2_manifest is None:
            limitations.append('missing_m2_manifest')
        if not comparable or not m1_population or not m2_population:
            limitations.append('population_fingerprints_not_comparable_or_missing')
        acceptance = source.get('compatibility_acceptance')
        pinned = {rel: _digest(root / rel) for rel in (
            'M1/manifest.json', 'M2/checkpoint.json', 'M2/bibtex.parquet')}
        if m2_manifest is not None:
            pinned['M2/manifest.json'] = _digest(root / 'M2/manifest.json')
        if limitations:
            if (not isinstance(acceptance, dict) or not acceptance.get('confirmed_by')
                    or not acceptance.get('reason') or not acceptance.get('recorded_at')
                    or acceptance.get('input_checksums') != pinned
                    or set(acceptance.get('limitations', [])) != set(limitations)):
                raise ValueError(f'Reduced source assurance for {member}: {limitations}; '
                                 'requires a scoped compatibility_acceptance audit')
            try:
                accepted_at = datetime.fromisoformat(acceptance['recorded_at'])
            except (TypeError, ValueError) as exc:
                raise ValueError('Compatibility acceptance needs an ISO timestamp') from exc
            if accepted_at.tzinfo is None:
                raise ValueError('Compatibility acceptance timestamp must include timezone')
        compatibility = dict(assurance='reduced' if limitations else 'population_verified',
            fingerprint_contract=contract1 if comparable else None,
            limitations=limitations, input_checksums=pinned,
            acceptance=acceptance if limitations else None,
            source_bytes_correspondence_verified=False)

        pool = build_candidate_pool(local['bibtex'], local['references'])
        fingerprint = pool_fingerprint(pool)
        plan_path, labels_path = Path(source['manual_plan']), Path(source['manual_labels'])
        plan = _json(plan_path)
        if plan.get('candidate_pool_sha256') != fingerprint:
            raise ValueError(f'Original manual plan fingerprint mismatch: {member}')
        entries = {(r['arxiv_id'], r['citation_key']): r for r in pool.entries.to_pylist()}
        refs = defaultdict(set)
        for row in pool.references.to_pylist():
            refs[row['arxiv_id']].add(row['ref_arxiv_id'])
        labels = _load_labels(labels_path, fingerprint, set(entries), refs)
        assignments = plan.get('manual_assignments', [])
        expected = {(a['arxiv_id'], k) for a in assignments for k in a['citation_keys']}
        if set(labels) != expected:
            raise ValueError(f'Labels do not exactly cover original manual plan: {member}')
        manual_counts = Counter(pub for pub, _ in labels)
        for pub in manual_counts:
            if pub in manual_owners:
                raise ValueError(f'Manual publication assigned twice: {pub}')
            manual_owners[pub] = member
        suspect = []
        for key, label in labels.items():
            entry = entries[key]
            if not any(entry.get(k) for k in ('title', 'authors', 'year', 'doi', 'url')):
                suspect.append(dict(member=member, **label, reason='no_bibliographic_evidence_in_table'))
        manual_checks.extend(suspect)
        counts = {r['arxiv_id']: r['bibtex_entries'] for r in pool.summary.to_pylist()}
        snapshots = defaultdict(list)
        for row in local['reference_snapshots'].to_pylist():
            if row['scope'] == 'version_query':
                snapshots[row['arxiv_id']].append(row)
        for pub in sorted(universe):
            stats = processed[pub].get('stats', {})
            reasons = []
            if stats.get('bibtex_after') != counts.get(pub, 0):
                raise ValueError(f'M2 BibTeX count differs from checkpoint: {pub}')
            if not counts.get(pub):
                reasons.append('no_exported_bibtex')
            if any(stats.get(k, 0) for k in ('versions_failed', 'versions_partial',
                    'versions_pending', 'missing', 'bibtex_unresolved',
                    'bibtex_unexportable', 'bibtex_conflicts')):
                reasons.append('incomplete_or_conflicting_m2')
            total = stats.get('versions_total', 0)
            if (total < 1 or stats.get('versions_parsed', 0) < 1 or
                    stats.get('versions_parsed', 0) + stats.get('versions_empty', 0) != total):
                reasons.append('unaccounted_or_unparsed_versions')
            rows = snapshots[pub]
            if (len(rows) != total or {r['version'] for r in rows} != set(range(1, total + 1))
                    or any(r['status'] != 'succeeded' or r['reference_count'] is None for r in rows)):
                reasons.append('incomplete_reference_snapshots')
            if pub in manual_counts:
                reasons.append('manual_publication')
            quality_rows.append(dict(arxiv_id=pub, source_member=member,
                bibtex_entries=counts.get(pub, 0), is_manual=pub in manual_counts,
                auto_eligible=not reasons, exclusion_reasons=reasons))
            owners[pub] = member
            combined_processed[pub] = dict(source_member=member, **processed[pub])

        source_paths = [root / rel for rel, _ in TABLES.values()]
        source_paths += [root / 'M1/manifest.json', root / 'M2/checkpoint.json', plan_path, labels_path]
        source_paths += [root / 'M2/manifest.json'] if (root / 'M2/manifest.json').is_file() else []
        for path in source_paths:
            receipt = dict(source_member=member, source_path=str(path.resolve()),
                bytes=path.stat().st_size, sha256=_digest(path))
            rel = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
            receipt['drive_file_id'] = source.get('drive_ids', {}).get(rel)
            receipts.append(receipt)
            if path.suffix == '.json' or path in (plan_path, labels_path):
                dest = output / 'originals' / member / rel
                if not dest.resolve().is_relative_to((output / 'originals' / member).resolve()):
                    raise ValueError('Original artifact path outside member root')
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
                if _digest(dest) != receipt['sha256']:
                    raise OSError(f'Copied artifact checksum mismatch: {path}')
        source_reports.append(dict(member=member, papers=len(universe),
            bibtex=local['bibtex'].num_rows, references=local['references'].num_rows,
            original_pool_sha256=fingerprint, manual_labels=len(labels),
            manual_publications=dict(manual_counts), labels_requiring_evidence_check=len(suspect),
            manual_quota_met=len(manual_counts) >= 5 and len(labels) >= 100
                and all(n >= 20 for n in manual_counts.values()),
            m2_manifest_available=(root / 'M2/manifest.json').is_file(),
            m1_m2_compatibility=compatibility))
        for name in TABLES:
            tables[name].append(local[name])
        del pool, entries, refs, labels
        gc.collect()

    merged = {}
    outputs = {}
    for name, parts in tables.items():
        table = pa.concat_tables(parts).sort_by([(k, 'ascending') for k in TABLES[name][1]])
        merged[name] = table
        rel = ('m2/' if name == 'bibtex' else 'm1/') + name + '.parquet'
        dest = output / rel; dest.parent.mkdir(parents=True, exist_ok=True)
        with pq.ParquetWriter(dest, table.schema, compression='snappy') as writer:
            for batch in table.to_batches(max_chunksize=65536):
                writer.write_batch(batch)
        outputs[rel] = dict(rows=table.num_rows, bytes=dest.stat().st_size, sha256=_digest(dest))
    fingerprint = streaming_pool_fingerprint(merged['bibtex'], merged['references'])
    provenance = pa.Table.from_pylist([dict(arxiv_id=p, source_member=m) for p,m in sorted(owners.items())])
    (output / 'provenance').mkdir()
    pq.write_table(provenance, output / 'provenance/publication_sources.parquet')
    _write_json(output / 'provenance/input_files.json', receipts)
    _write_json(output / 'quality/checkpoint_sources.json', dict(
        scope='read_only_combined_quality_evidence_not_parser_resume', processed=combined_processed))
    pq.write_table(pa.Table.from_pylist(quality_rows), output / 'quality/publications.parquet')
    _write_json(output / 'manual_publications.json', dict(publications=sorted(manual_owners), owners=manual_owners))
    _write_json(output / 'manual_evidence_checks.json', manual_checks)
    eligible = sum(row['auto_eligible'] for row in quality_rows)
    required = max(2 * len(sources), (len(owners) - len(manual_owners) + 9) // 10)
    report = dict(schema_version=1, input_merge_ok=True,
        source_assurance='reduced' if any(r['m1_m2_compatibility']['limitations']
                                        for r in source_reports) else 'population_verified',
        members=source_reports, publications=len(owners), bibtex=merged['bibtex'].num_rows,
        references=merged['references'].num_rows, manual_publications=len(manual_owners),
        manual_labels=sum(r['manual_labels'] for r in source_reports),
        manual_labels_requiring_evidence_check=len(manual_checks),
        manual_ready_for_final_groundtruth=not manual_checks and all(r['manual_quota_met'] for r in source_reports),
        eligible_auto_publications=eligible, minimum_auto_publications=required,
        enough_inputs_for_auto=eligible >= required,
        exclusion_reason_counts=dict(Counter(reason for r in quality_rows for reason in r['exclusion_reasons'])),
        candidate_pool_sha256=fingerprint,
        limitations=['Original manual files retain source fingerprints; no labels rebound or final groundtruth exported.',
                    'Elements, hierarchy, version_references and DOI enrichment are outside this matcher-input bundle.',
                    'Per-member evidence checks flag insufficient table metadata, not proof the human decision is false.'])
    _write_json(output / 'validation_report.json', report)
    _write_json(output / 'corpus_manifest.json', dict(schema_version=1,
        scope='merged_group_matcher_inputs', candidate_pool_sha256=fingerprint,
        source_members=sorted(set(owners.values())), outputs=outputs,
        artifact_checksums={p.relative_to(output).as_posix(): _digest(p)
                            for p in sorted(output.rglob('*')) if p.is_file()},
        original_manual_files_unchanged=True, doi_enrichment_included=False))
    (output / '_SUCCESS').write_text('input_merge_completed\n', encoding='utf-8')
    return report


def _inputs_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources', type=Path, required=True, help='JSON list of member input paths')
    parser.add_argument('--out', type=Path, required=True, help='New output directory')
    args = parser.parse_args()
    report = build_group_inputs(_json(args.sources), args.out, log=lambda s: print(s, flush=True))
    print(json.dumps(report, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------------
# Freeze auto
# ------------------------------------------------------------------------


def _checked_files(root, checksums):
    for name, expected in checksums.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError(f'Missing or unsafe artifact: {name}')
        if _digest(path) != expected:
            raise ValueError(f'Checksum mismatch: {path}')


def verify_freeze(root):
    from .auto_matcher import verify_auto_output, verify_implementation

    root = Path(root)
    if not (root / '_SUCCESS').is_file():
        raise ValueError('Freeze is incomplete')
    manifest = _json(root / 'freeze_manifest.json')
    if _digest(root / 'freeze_manifest.json') != (root / '_SUCCESS').read_text().strip():
        raise ValueError('Freeze manifest checksum mismatch')
    checksums = manifest.get('artifact_checksums')
    required = {
        'auto/_SUCCESS', 'auto/summary.json', 'auto/auto_labels.parquet',
        'auto/pair_evidence.parquet', 'auto/review_queue.parquet',
        'inputs/_SUCCESS', 'inputs/corpus_manifest.json',
        'inputs/m2/bibtex.parquet', 'inputs/m1/references.parquet',
        'inputs/manual_publications.json', 'inputs/manual_evidence_checks.json',
        'inputs/quality/publications.parquet', 'publication_selection.parquet',
        'selected_publications.json', 'selected_publications.parquet',
        'source_receipts/run_config.json', 'source_receipts/summary.json',
    }
    if not isinstance(checksums, dict) or required - checksums.keys():
        missing = required - checksums.keys() if isinstance(checksums, dict) else required
        raise ValueError(f'Freeze checksum coverage missing: {sorted(missing)}')
    # A frozen tree is immutable. A complete inventory also covers variable
    # artifacts (original manual files and archived implementation modules).
    inventory = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()
                 and p not in (root / 'freeze_manifest.json', root / '_SUCCESS')}
    if set(checksums) != inventory:
        raise ValueError('Freeze checksum coverage differs from the complete artifact inventory')
    _checked_files(root, checksums)
    config = _json(root / 'source_receipts/run_config.json')
    verify_implementation(config, archive_root=root / 'implementation', allow_legacy=True)
    automatic = verify_auto_output(root / 'auto')
    corpus = _json(root / 'inputs/corpus_manifest.json')
    corpus_checksums = corpus.get('artifact_checksums')
    required_inputs = {'m2/bibtex.parquet', 'm1/references.parquet',
                       'manual_publications.json', 'manual_evidence_checks.json',
                       'quality/publications.parquet'}
    if not isinstance(corpus_checksums, dict) or required_inputs - corpus_checksums.keys():
        raise ValueError('Corpus checksum coverage missing required freeze inputs')
    if any(checksums.get('inputs/' + name) != digest for name, digest in corpus_checksums.items()):
        raise ValueError('Corpus checksums differ from freeze receipts')
    _checked_files(root / 'inputs', corpus_checksums)
    fingerprint = manifest.get('candidate_pool_sha256')
    if not fingerprint or any(value != fingerprint for value in (
            automatic.get('candidate_pool_sha256'), corpus.get('candidate_pool_sha256'))):
        raise ValueError('Frozen auto and corpus fingerprints differ')
    return manifest


def _filter_file(source, target, selected):
    ids = pa.array(sorted(selected), type=pa.string())
    reader = pq.ParquetFile(source)
    count = 0
    with pq.ParquetWriter(target, reader.schema_arrow, compression='snappy') as writer:
        for batch in reader.iter_batches(batch_size=32768):
            table = pa.Table.from_batches([batch])
            table = table.filter(pc.is_in(table['arxiv_id'], value_set=ids))
            if table.num_rows:
                writer.write_table(table)
                count += table.num_rows
    return count


def freeze_auto(corpus, auto_run, output, *, expected_publications=None):
    from .auto_matcher import verify_auto_output, verify_implementation, _implementation_paths
    corpus, auto_run, output = map(Path, (corpus, auto_run, output))
    for source in (corpus, auto_run):
        if not (source / '_SUCCESS').is_file():
            raise ValueError(f'Incomplete source: {source}')
        if output.resolve().is_relative_to(source.resolve()) or source.resolve().is_relative_to(output.resolve()):
            raise ValueError('Output must be separate from both sources')
    if output.exists():
        raise FileExistsError(output)
    cm = _json(corpus / 'corpus_manifest.json')
    summary = verify_auto_output(auto_run)
    config = _json(auto_run / 'run_config.json')
    _checked_files(corpus, cm['artifact_checksums'])
    if summary['candidate_pool_sha256'] != cm['candidate_pool_sha256']:
        raise ValueError('Auto run belongs to another corpus')
    for name in ('m2/bibtex.parquet', 'm1/references.parquet'):
        if config['input_checksums'].get(str((corpus / name).resolve())) != _digest(corpus / name):
            raise ValueError(f'Run input receipt mismatch: {name}')
    verify_implementation(config)

    quality = pq.read_table(corpus / 'quality/publications.parquet').to_pylist()
    manual = set(_json(corpus / 'manual_publications.json')['publications'])
    refs = {}
    for batch in pq.ParquetFile(corpus / 'm1/references.parquet').iter_batches(columns=['arxiv_id', 'ref_arxiv_id']):
        for row in batch.to_pylist():
            refs.setdefault(row['arxiv_id'], set()).add(row['ref_arxiv_id'])
    bib_counts, missing, bib_keys = Counter(), Counter(), {}
    for batch in pq.ParquetFile(corpus / 'm2/bibtex.parquet').iter_batches(
            columns=['arxiv_id', 'citation_key', 'title', 'authors', 'year', 'doi', 'url']):
        for row in batch.to_pylist():
            pub = row['arxiv_id']
            bib_counts[pub] += 1
            bib_keys.setdefault(pub, hashlib.sha256()).update(
                json.dumps(row['citation_key'], ensure_ascii=False).encode('utf-8') + b'\n')
            if refs.get(pub) and not any(row[name] for name in ('title', 'authors', 'year', 'doi', 'url')):
                missing[pub] += 1
    counts, previous, auto_keys = {}, None, {}
    for batch in pq.ParquetFile(auto_run / 'auto_labels.parquet').iter_batches():
        for row in batch.to_pylist():
            pub = row['arxiv_id']
            key = (pub, row['citation_key'])
            if previous is not None and key <= previous:
                raise ValueError('Auto label keys are not unique and sorted')
            previous = key
            auto_keys.setdefault(pub, hashlib.sha256()).update(
                json.dumps(row['citation_key'], ensure_ascii=False).encode('utf-8') + b'\n')
            status, target = row['label_status'], row['groundtruth_arxiv_id']
            if status not in ('matched', 'no_match', 'needs_review'):
                raise ValueError(f'Invalid status: {status}')
            if (status == 'matched' and target not in refs.get(pub, set())) or (status != 'matched' and target is not None):
                raise ValueError(f'Invalid target: {key}')
            counts.setdefault(pub, Counter())[status] += 1
    selected, ledger = set(), []
    for row in quality:
        pub = row['arxiv_id']
        reasons = list(row['exclusion_reasons'])
        tally = counts.get(pub, Counter())
        if pub in manual:
            reasons.append('manual_publication')
        if not row['auto_eligible'] and not reasons:
            reasons.append('input_not_eligible')
        if not bib_counts[pub]:
            reasons.append('no_bibtex')
        if (sum(tally.values()) != bib_counts[pub] or
                (bib_counts[pub] and (pub not in auto_keys or
                 auto_keys[pub].hexdigest() != bib_keys[pub].hexdigest()))):
            reasons.append('incomplete_auto')
        if tally['needs_review']:
            reasons.append('needs_review')
        if missing[pub]:
            reasons.append('insufficient_bibliographic_evidence')
        accepted = not reasons
        if accepted:
            selected.add(pub)
        ledger.append(dict(arxiv_id=pub, source_member=row['source_member'], selected=accepted,
                           bibtex_entries=bib_counts[pub], matched=tally['matched'],
                           no_match=tally['no_match'], needs_review=tally['needs_review'],
                           insufficient_evidence_entries=missing[pub], reasons=sorted(set(reasons))))
    if expected_publications is not None and len(selected) != expected_publications:
        raise ValueError(f'Selection changed: {len(selected)} != {expected_publications}')
    if not selected or selected & manual:
        raise ValueError('Empty selection or overlap with manual')

    output.mkdir(parents=True)
    shutil.copytree(corpus, output / 'inputs')
    _checked_files(output / 'inputs', cm['artifact_checksums'])
    auto = output / 'auto'
    auto.mkdir()
    rows = _filter_file(auto_run / 'auto_labels.parquet', auto / 'auto_labels.parquet', selected)
    pairs = _filter_file(auto_run / 'pair_evidence.parquet', auto / 'pair_evidence.parquet', selected)
    if rows != sum(bib_counts[pub] for pub in selected):
        raise ValueError('Filtered label count mismatch')
    expected_pairs = sum(bib_counts[pub] * len(refs.get(pub, ())) for pub in selected)
    if pairs != expected_pairs:
        raise ValueError('Filtered pair evidence count mismatch')
    queue_schema = pq.ParquetFile(auto_run / 'review_queue.parquet').schema_arrow
    pq.write_table(pa.Table.from_batches([], schema=queue_schema), auto / 'review_queue.parquet')
    totals = {status: sum(counts[pub][status] for pub in selected)
              for status in ('matched', 'no_match', 'needs_review')}
    frozen_summary = dict(summary, publications=sorted(selected), counts=totals,
                          completed_publications=sorted(selected), review_publications=[],
                          excluded_publications=sorted(manual), frozen_selection=True)
    frozen_summary['output_checksums'] = {name: _digest(auto / name) for name in
        ('auto_labels.parquet', 'pair_evidence.parquet', 'review_queue.parquet')}
    _write_json(auto / 'summary.json', frozen_summary)
    (auto / '_SUCCESS').touch()
    pq.write_table(pa.Table.from_pylist(ledger), output / 'publication_selection.parquet')
    pq.write_table(pa.Table.from_pylist([row for row in ledger if row['selected']]),
                   output / 'selected_publications.parquet')
    _write_json(output / 'selected_publications.json', sorted(selected))
    for name in ('summary.json', 'run_config.json'):
        target = output / 'source_receipts' / name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(auto_run / name, target)
    code = output / 'implementation'
    code.mkdir()
    for name, path in _implementation_paths().items():
        target = code / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    verify_implementation(config, archive_root=code)
    verify_implementation(config)
    _checked_files(corpus, cm['artifact_checksums'])
    if verify_auto_output(auto_run) != summary:
        raise ValueError('Auto receipt changed during freeze')
    manifest = dict(schema_version=1, created_at=datetime.now(timezone.utc).isoformat(),
        candidate_pool_sha256=cm['candidate_pool_sha256'], policy=summary['policy'],
        source_corpus=str(corpus.resolve()), source_auto_run=str(auto_run.resolve()),
        selected_publications=len(selected), labeled_entries=rows, evidence_pairs=pairs,
        counts=totals, members=dict(Counter(row['source_member'] for row in ledger if row['selected'])),
        selection_rule='input eligible, outside manual, complete auto, no review, no blank query with candidates',
        selection_limitation='Outcome-dependent selection; not an unbiased accuracy sample or human-verified gold.',
        final_groundtruth_ready=False, manual_evidence_holds=_json(corpus / 'manual_evidence_checks.json'),
        artifact_checksums={p.relative_to(output).as_posix(): _digest(p)
                            for p in sorted(output.rglob('*')) if p.is_file()})
    _write_json(output / 'freeze_manifest.json', manifest)
    (output / '_SUCCESS').write_text(_digest(output / 'freeze_manifest.json') + '\n', encoding='ascii')
    verify_freeze(output)
    return manifest


def _freeze_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus')
    parser.add_argument('--auto-run')
    parser.add_argument('--out')
    parser.add_argument('--expected-publications', type=int)
    parser.add_argument('--verify')
    args = parser.parse_args()
    if args.verify:
        result = verify_freeze(args.verify)
    else:
        if not all((args.corpus, args.auto_run, args.out)):
            parser.error('--corpus, --auto-run and --out are required')
        result = freeze_auto(args.corpus, args.auto_run, args.out,
                             expected_publications=args.expected_publications)
    print(json.dumps({k: v for k, v in result.items() if k not in ('artifact_checksums', 'manual_evidence_holds')},
                     ensure_ascii=False, indent=2))


def main():
    import sys
    commands = {'inputs': _inputs_cli, 'freeze': _freeze_cli}
    if len(sys.argv) > 1 and sys.argv[1] in commands:
        command = sys.argv.pop(1)
        return commands[command]()
    if len(sys.argv) > 1 and sys.argv[1] in ('-h', '--help'):
        print('Additional commands: inputs, freeze')
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inputs', 'freeze'])
    parser.parse_args()


if __name__ == '__main__':
    main()
