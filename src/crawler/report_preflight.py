"""Read-only four-range preflight and verified aggregate publication.

No crawler, credentials, progress-store reconstruction, or corpus traversal.
"""
import csv
import copy
import hashlib
import importlib.metadata
import json
import math
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import subprocess
import sys
import uuid
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pyarrow.parquet as pq

from .export import PAPER_SCHEMA, REFERENCE_SCHEMA, VERSION_REFERENCE_SCHEMA, SNAPSHOT_SCHEMA
from .ids import generate_ids
from .m1_report import prepare_report, prepare_combined_report
from .storage import atomic_json, digest

RANGES = {
    '2024-10_23025_to_2024-11_03798': ('2024-10', 23025, '2024-11', 3798),
    '2024-11_18799_to_2024-12_03847': ('2024-11', 18799, '2024-12', 3847),
    '2025-04_02523_to_2025-04_07522': ('2025-04', 2523, '2025-04', 7522),
    '2025-05_05666_to_2025-05_10665': ('2025-05', 5666, '2025-05', 10665),
}
SCHEMAS = dict(zip(('papers.parquet', 'references.parquet', 'version_references.parquet',
                   'reference_snapshots.parquet'),
                  (PAPER_SCHEMA, REFERENCE_SCHEMA, VERSION_REFERENCE_SCHEMA, SNAPSHOT_SCHEMA)))
REQUIRED = set(SCHEMAS) | {'paper_metrics.csv', 'version_metrics.csv', 'run_metrics.json',
                          'reference_conflicts.json'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def read_json(path):
    with Path(path).open(encoding='utf8') as stream:
        return json.load(stream)


def csv_rows(path, required):
    with path.open(newline='', encoding='utf8') as stream:
        reader = csv.DictReader(stream)
        require(set(required) <= set(reader.fieldnames or []), f'{path.name}: missing columns')
        rows = list(reader)
    require(all(None not in row for row in rows), f'{path.name}: malformed CSV')
    return rows


def inventory(specs):
    """Cheap inventory only. No table scans or checksum reads."""
    result = []
    for spec in specs:
        root = Path(spec['runtime'])
        try:
            require(root.is_dir() and (root / 'exports').is_dir(),
                    'Runtime/exports inaccessible; resolve shortcut or supply runtime override')
            for child in sorted((root / 'exports').iterdir()):
                if not child.is_dir():
                    continue
                row = {'range': spec['key'], 'export': child.name, 'state': 'unvalidated'}
                try:
                    manifest = read_json(child / 'manifest.json')
                    require(isinstance(manifest, dict), 'Manifest must be a JSON object')
                    row.update({key: manifest.get(key) for key in (
                        'run_id', 'schema_version', 'assigned_ids', 'papers', 'input_fingerprint',
                        'config_fingerprint', 'schema_fingerprint', 'contributing_run_ids')})
                except (OSError, ValueError, TypeError) as exc:
                    row.update(state='invalid', reason=str(exc))
                result.append(row)
        except (OSError, ValueError) as exc:
            result.append({'range': spec['key'], 'state': 'inaccessible', 'reason': str(exc)})
    return result


def runtime_state(root):
    """Bounded stat receipts, including metric/log inputs actually consumed by reporter."""
    require(not (root / 'progress/active_run.json').exists(),
            'Active crawler marker: stop writer and request frozen snapshot; do not remove marker here')
    paths = [root / 'completed.json', root / 'progress/jobs.csv',
             root / 'progress/jobs.journal.jsonl']
    paths += list((root / 'metrics').glob('*/*'))
    paths += list((root / 'logs').glob('*/events.jsonl'))
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in paths if p.is_file()}


def validate_candidate(export, spec, *, progress=None):
    started = time.perf_counter()
    hashed_bytes = 0
    root = Path(spec['runtime']).resolve(strict=True)
    export = Path(export).resolve(strict=True)
    require(export.parent == (root / 'exports').resolve(), 'Export must be immediate runtime/exports child')
    require(not (export / 'manifest.json').is_symlink(), 'Linked manifest is unsafe')
    expected = generate_ids(**spec['range'])
    manifest = read_json(export / 'manifest.json')
    require(isinstance(manifest, dict), 'Manifest must be a JSON object')
    require(manifest['schema_version'] == 3, 'Unsupported schema version')
    checksums = manifest['checksums']
    require(isinstance(checksums, dict), 'Checksums must be an object')
    require(REQUIRED <= set(checksums), 'Required files missing from checksums')
    for name, checksum in checksums.items():
        require(name not in ('', '.', '..') and Path(name).name == name and '\\' not in name,
                f'Unsafe manifest path: {name}')
        path = export / name
        require(not path.is_symlink() and path.is_file(), f'Missing/linked file: {name}')
        if progress:
            progress(f'validate {spec["key"]}/{export.name}: checksum {name} ({path.stat().st_size} bytes)')
        require(digest(path) == checksum, f'Checksum mismatch: {name}')
        hashed_bytes += path.stat().st_size
    require(manifest['input_fingerprint'] == fingerprint(sorted(expected)), 'Wrong input fingerprint')
    schema_fp = hashlib.sha256(''.join(str(s) for s in SCHEMAS.values()).encode()).hexdigest()
    require(manifest['schema_fingerprint'] == schema_fp, 'Schema fingerprint mismatch')
    for name, schema in SCHEMAS.items():
        if progress:
            progress(f'validate {spec["key"]}/{export.name}: decode {name}')
        require(pq.read_schema(export / name).equals(schema), f'Schema mismatch: {name}')
        # Decode all batches to catch corrupt pages, without materializing corpus tables.
        for batch in pq.ParquetFile(export / name).iter_batches(batch_size=4096):
            for field in schema:
                if not field.nullable:
                    require(batch.column(batch.schema.get_field_index(field.name)).null_count == 0,
                            f'Null key: {name}/{field.name}')
    papers = csv_rows(export / 'paper_metrics.csv', ('arxiv_id', 'discovery_status', 'metadata_exported', 'reference_count'))
    versions = csv_rows(export / 'version_metrics.csv', ('arxiv_id', 'version', 'metadata_status', 'source_status', 'references_status'))
    ids = [r['arxiv_id'] for r in papers]
    require(all(re.fullmatch(r'\d{2}(0[1-9]|1[0-2])\.\d{5}', i) for i in ids), 'Invalid assigned ID syntax')
    require(len(ids) == len(set(ids)) == manifest['assigned_ids'] == len(expected)
            and set(ids) == set(expected), 'Duplicate rows or wrong expected assignment')
    require(manifest['missing_expected_jobs'] == 0, 'Missing selected discovery jobs')
    id_set = set(ids)
    for row in papers:
        value = row['reference_count']
        require(value == '' or (value.isdigit() and int(value) >= 0), 'Invalid paper reference count')
    require(all(r['metadata_exported'] in ('True', 'False') for r in papers), 'Invalid metadata_exported')
    require(sum(r['metadata_exported'] == 'True' for r in papers) == manifest['papers']
            == pq.ParquetFile(export / 'papers.parquet').metadata.num_rows, 'Inconsistent paper counters')
    require(manifest['references'] == pq.ParquetFile(export / 'references.parquet').metadata.num_rows,
            'Inconsistent reference counter')
    require(manifest['version_reference_links'] == pq.ParquetFile(export / 'version_references.parquet').metadata.num_rows,
            'Inconsistent version reference counter')
    for row in versions:
        for field in ('compressed_bytes', 'unpacked_bytes', 'kept_bytes'):
            value = row.get(field)
            require(value in (None, '') or (math.isfinite(float(value)) and float(value) >= 0),
                    f'Invalid nonnegative byte measurement: {field}')
    keys = [(r['arxiv_id'], int(r['version'])) for r in versions]
    require(len(keys) == len(set(keys)) and all(p in id_set and v > 0 for p, v in keys),
            'Duplicate version keys or invalid paper linkage')
    for rows, fields in ((papers, ('discovery_status',)), (versions, ('metadata_status', 'source_status', 'references_status'))):
        for row in rows:
            for field in fields:
                allowed = {'succeeded', 'failed', 'not_found'} if field in ('discovery_status', 'metadata_status') else {'succeeded', 'failed', 'no_tex', 'not_found'} if field == 'source_status' else {'succeeded', 'failed', 'not_found'}
                require(row[field] in allowed, f'Nonterminal/unknown {field}: {row[field]}')
    # Project only identity columns, stream large reference tables.
    paper_keys = []
    for batch in pq.ParquetFile(export / 'papers.parquet').iter_batches(columns=['arxiv_id']):
        paper_keys.extend(batch.column(0).to_pylist())
    require(len(paper_keys) == len(set(paper_keys)) and set(paper_keys) ==
            {r['arxiv_id'] for r in papers if r['metadata_exported'] == 'True'},
            'Paper table linkage mismatch')
    exported_set = set(paper_keys)
    key_set = set(keys)
    # Disk-backed uniqueness avoids retaining millions of reference pairs in RAM.
    with TemporaryDirectory(prefix='m1-keys-') as temporary:
        with sqlite3.connect(str(Path(temporary) / 'keys.sqlite')) as database:
            database.execute('CREATE TABLE seen (table_name TEXT, identity TEXT, PRIMARY KEY(table_name, identity))')
            for name, fields in (('references.parquet', ['arxiv_id', 'ref_arxiv_id']),
                                 ('version_references.parquet', ['arxiv_id', 'version', 'ref_arxiv_id'])):
                for batch in pq.ParquetFile(export / name).iter_batches(columns=fields, batch_size=4096):
                    for item in batch.to_pylist():
                        identity = json.dumps([item[f] for f in fields])
                        try:
                            database.execute('INSERT INTO seen VALUES (?, ?)', (name, identity))
                        except sqlite3.IntegrityError as exc:
                            raise ValueError(f'Duplicate reference key: {name}') from exc
                        require(item['arxiv_id'] in exported_set, f'Reference paper linkage: {name}')
                        if 'version' in item:
                            require((item['arxiv_id'], item['version']) in key_set, 'Reference version linkage')
    snapshots = pq.read_table(export / 'reference_snapshots.parquet').to_pylist()
    skeys = [(r['arxiv_id'], r['version']) for r in snapshots]
    require(len(skeys) == len(set(skeys)), 'Duplicate reference snapshot key')
    for row in snapshots:
        key = (row['arxiv_id'], row['version'])
        require(row['arxiv_id'] in id_set and row['version'] >= 0 and
                (row['version'] == 0 or key in key_set), 'Invalid snapshot linkage')
        require(row['status'] in ('succeeded', 'failed', 'not_found'), 'Nonterminal/unknown snapshot status')
        count = row['reference_count']
        require((row['status'] == 'succeeded' and type(count) is int and count >= 0)
                or (row['status'] in ('failed', 'not_found') and count is None), 'Snapshot status/count inconsistent')
    snapshot_map = {k: r for k, r in zip(skeys, snapshots)}
    for key, row in zip(keys, versions):
        require(key in snapshot_map and snapshot_map[key]['status'] == row['references_status'],
                'Missing or inconsistent version reference snapshot')
    for field, count in {
        'version_snapshots': sum(r['version'] > 0 and r['reference_count'] is not None for r in snapshots),
        'version_snapshots_missing': sum(r['version'] > 0 and r['reference_count'] is None for r in snapshots),
        'version_snapshots_empty': sum(r['version'] > 0 and r['reference_count'] == 0 for r in snapshots),
        'missing_reference_snapshots': sum(r['reference_count'] == '' for r in papers),
        'valid_empty_reference_snapshots': sum(r['reference_count'] == '0' for r in papers),
    }.items():
        require(manifest[field] == count, f'Inconsistent counter: {field}')
    require(isinstance(read_json(export / 'reference_conflicts.json'), list), 'Invalid reference conflicts JSON')
    runs = read_json(export / 'run_metrics.json')
    require(isinstance(runs, list) and all(isinstance(r, dict) for r in runs), 'Invalid run metrics JSON')
    run_ids = [r['run_id'] for r in runs]
    require(len(run_ids) == len(set(run_ids)), 'Duplicate run IDs')
    require(all(isinstance(i, str) and re.fullmatch(r'[A-Za-z0-9_-]+', i) for i in run_ids), 'Unsafe run ID')
    contributing = manifest['contributing_run_ids']
    require(len(contributing) == len(set(contributing)) and set(contributing) <= set(run_ids),
            'Missing/duplicate contributing run IDs')
    completion = read_json(root / 'completed.json')
    require(isinstance(completion, dict), 'Completion must be a JSON object')
    require(bool(completion.get('completed_at')), 'Missing completion timestamp')
    require(completion.get('incomplete') is not True, 'Completion explicitly marked incomplete')
    status_counts = completion.get('status_counts', {})
    require(isinstance(status_counts, dict), 'Invalid completion status_counts')
    for stage, counts in status_counts.items():
        if stage == 'legacy_references':
            continue  # historical v0 telemetry is distinct from current version jobs
        if isinstance(counts, dict):
            require(not counts.get('pending', 0) and not counts.get('running', 0),
                    f'Completion has nonterminal {stage} jobs')
    for field in ('pending', 'running'):
        if field in completion:
            require(completion[field] == 0, f'Completion has {field} jobs')
    datetime.fromisoformat(completion['completed_at'])
    if 'expected_papers' in completion:
        require(completion['expected_papers'] == len(expected), 'Completion assigned count mismatch')
    if 'contributing_run_ids' in completion:
        require(set(completion['contributing_run_ids']) == set(contributing), 'Completion run IDs mismatch')
    if 'range' in completion:
        require(generate_ids(**completion['range']) == expected, 'Completion range mismatch')
    warnings = ['completed.json is not proof of successful crawling; terminal failures remain visible.',
                'Final snapshot is operator-attested; completion has no export-content binding.']
    return {'export': export.name, 'manifest_sha256': digest(export / 'manifest.json'),
            'manifest': manifest, 'assigned_ids': expected, 'warnings': warnings,
            'validation_io': {'checksum_bytes': hashed_bytes, 'checksum_files': len(checksums),
                              'elapsed_seconds': time.perf_counter() - started},
            'completion_evidence': {k: completion.get(k) for k in ('completed_at', 'expected_papers', 'contributing_run_ids', 'status_counts')},
            'status_counts': {f: dict(Counter(r[f] for r in rows)) for rows, f in (
                (papers, 'discovery_status'), (versions, 'metadata_status'), (versions, 'source_status'),
                (versions, 'references_status'))}}


def _request_identity(specs, expected_total, frozen_confirmed):
    return {'specs': [copy.deepcopy({**s, 'runtime': str(Path(s['runtime']).resolve())}) for s in specs],
            'expected_total': expected_total, 'frozen_confirmed': frozen_confirmed}


def _candidate_inventory(root):
    """Cheap automatic-selection receipt: immediate directory names and targets."""
    return {child.name: str(child.resolve(strict=True))
            for child in sorted((root / 'exports').iterdir()) if child.is_dir()}


def _check_candidate_inventory(spec, row):
    if not spec.get('export'):
        require(row.get('candidate_inventory') == _candidate_inventory(Path(spec['runtime'])),
                'Candidate inventory changed; rerun preflight and review selection')


def preflight(specs, *, expected_total, frozen_confirmed=False, progress=None):
    require(len(specs) == 4 and {s['key'] for s in specs} == set(RANGES), 'Exactly four expected ranges required')
    roots = [Path(s['runtime']).resolve(strict=True) for s in specs]
    require(len(set(roots)) == 4, 'Duplicate physical runtime paths')
    audit = {'ready': False, 'ranges': [], 'errors': [], 'runtime_receipts': {},
             'request_identity': _request_identity(specs, expected_total, frozen_confirmed)}
    all_ids, all_runs, all_exports = set(), set(), set()
    for spec, root in zip(specs, roots):
        row = {'key': spec['key'], 'candidates': [], 'selected': None}
        audit['ranges'].append(row)
        try:
            bounds = RANGES[spec['key']]
            require(tuple(spec['range'][k] for k in ('start_month', 'start_id', 'end_month', 'end_id')) == bounds,
                    'Range bounds do not match assignment')
            require(bool(spec.get('authority')), 'Document authoritative config/assignment source')
            before = runtime_state(root)
            if not spec.get('export'):
                row['candidate_inventory'] = _candidate_inventory(root)
            for child in sorted((root / 'exports').iterdir()):
                if not child.is_dir():
                    continue
                candidate = {'export': child.name, 'valid': False}
                if spec.get('export') and child.name != spec['export']:
                    candidate.update(state='not_validated', reason='Explicit override: inventory only, not eligible for selection')
                    row['candidates'].append(candidate)
                    continue
                try:
                    candidate.update(validate_candidate(child, spec, progress=progress), valid=True)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    candidate['error'] = str(exc)
                row['candidates'].append(candidate)
            override = spec.get('export')
            valid = [c for c in row['candidates'] if c['valid'] and (not override or c['export'] == override)]
            # Any rejected candidate could be the intended final snapshot; no older automatic fallback.
            require(override or all(c['valid'] for c in row['candidates']),
                    'Rejected candidate present: inspect audit and explicitly select intended final export')
            require(len(valid) == 1, 'Select exactly one validated export explicitly when ambiguous')
            require(frozen_confirmed, 'Operator must confirm writers stopped and intended final snapshots reviewed')
            chosen = valid[0]
            ids, runs = set(chosen['assigned_ids']), set(chosen['manifest']['contributing_run_ids'])
            require(not all_ids.intersection(ids), 'Overlapping assigned IDs')
            require(not all_runs.intersection(runs), 'Duplicate run IDs across ranges')
            physical = (root / 'exports' / chosen['export']).resolve(strict=True)
            require(physical not in all_exports, 'Duplicate physical export paths')
            all_ids.update(ids); all_runs.update(runs); all_exports.add(physical)
            _check_candidate_inventory(spec, row)
            require(before == runtime_state(root), 'Runtime changed: request frozen snapshot')
            audit['runtime_receipts'][spec['key']] = before
            row.update(selected=chosen['export'], rationale='Explicit override validated' if override else 'Only candidate; operator final-snapshot attestation')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row['error'] = str(exc)
            audit['errors'].append(f"{spec['key']}: {exc}")
    if len(all_ids) != expected_total:
        audit['errors'].append(f'Assignment total {len(all_ids)} != authoritative total {expected_total}')
    audit['ready'] = not audit['errors']
    return audit


def environment(code_root):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(code_root), *args], text=True).strip()
    return {'source_commit': git('rev-parse', 'HEAD'), 'dirty': bool(git('status', '--porcelain')),
            'python': sys.version.split()[0],
            'dependencies': {name: importlib.metadata.version(name) for name in ('pyarrow', 'PyYAML')}}


def verify_snapshot(path):
    path = Path(path)
    marker = read_json(path / 'complete.json')
    require(marker.get('complete') is True, 'Snapshot is not complete')
    require({'summary.json', 'distributions.json', 'audit.json', 'provenance.json',
             'metric_dictionary.md'} <= set(marker['checksums']), 'Incomplete output checksum inventory')
    checksums = marker['checksums']
    expected_per_range = {f'per_range/{key}/{name}' for key in RANGES
                          for name in ('summary.json', 'distributions.json')}
    require(expected_per_range <= set(checksums), 'Missing per-range checksum inventory')
    per_range = path / 'per_range'
    require(per_range.is_dir() and not per_range.is_symlink(), 'Missing/linked per_range directory')
    require({p.name for p in per_range.iterdir()} == set(RANGES), 'Unknown or missing per-range directories')
    for directory in per_range.iterdir():
        require(directory.is_dir() and not directory.is_symlink(), 'Invalid/linked per-range directory')
        require({p.name for p in directory.iterdir()} == {'summary.json', 'distributions.json'},
                'Unknown or missing per-range files')
    for name, checksum in checksums.items():
        require(Path(name).is_relative_to('.') and '..' not in Path(name).parts,
                'Unsafe output path')
        target = path / name
        require(not target.is_symlink() and all(not ancestor.is_symlink()
                for ancestor in target.parents if ancestor != path.parent), 'Linked snapshot file/path')
        require(digest(target) == checksum, f'Output checksum mismatch: {name}')
    return marker


def validate_aggregates(summary, distributions):
    """Independent output checks without implementing a second aggregation."""
    def finite(value):
        if isinstance(value, dict):
            for item in value.values(): finite(item)
        elif isinstance(value, list):
            for item in value: finite(item)
        elif isinstance(value, float):
            require(math.isfinite(value), 'Nonfinite output measurement')
    finite(summary); finite(distributions)
    coverage = summary['coverage']
    for status, total in (('discovery_status', 'assigned_papers'),
                          ('metadata_status', 'metadata_versions_total'),
                          ('source_status', 'source_versions_total'),
                          ('reference_status', 'reference_versions_total')):
        require(sum(coverage[status].values()) == coverage[total], f'Output status denominator: {status}')
    for key, numerator, denominator in (
        ('paper_export_rate', coverage['exported_papers'], coverage['assigned_papers']),
        ('metadata_version_success_rate', coverage['metadata_versions_succeeded'], coverage['metadata_versions_total']),
        ('source_coverage_rate', coverage['source_status'].get('succeeded', 0) + coverage['source_status'].get('no_tex', 0), coverage['source_versions_total']),
        ('tex_availability_rate', coverage['source_status'].get('succeeded', 0), coverage['source_versions_total']),
        ('reference_version_success_rate', coverage['reference_versions_succeeded'], coverage['reference_versions_total']),
    ):
        expected = numerator / denominator if denominator else None
        require(coverage[key] == expected, f'Output ratio mismatch: {key}')
    for values, section, mean_key, count_key in (
        (distributions['references_per_successful_version'], 'references',
         'mean_per_successful_version', 'successful_version_sample_count'),
        (distributions['paper_observed_spans_seconds'], 'performance',
         'paper_observed_span_mean_seconds', 'paper_observed_span_sample_count'),
    ):
        require(len(values) == summary[section][count_key], 'Output distribution count mismatch')
        mean = summary[section][mean_key]
        require((not values and mean is None) or
                (bool(values) and mean is not None and math.isclose(sum(values) / len(values), mean)),
                'Output distribution mean mismatch')


def publish(specs, output_root, *, expected_total, frozen_confirmed, code_root,
            preflight_audit=None, progress=None):
    """Reuse validated tables only for identical specs and unchanged frozen inputs.

    Publication always rechecks manifest identity, runtime receipts and final hashes.
    """
    audit = preflight_audit if preflight_audit is not None else preflight(
        specs, expected_total=expected_total, frozen_confirmed=frozen_confirmed, progress=progress)
    require(audit.get('request_identity') == _request_identity(specs, expected_total, frozen_confirmed),
            'Preflight request changed; rerun preflight')
    require(audit['ready'], json.dumps(audit['errors']))
    for spec, row in zip(specs, audit['ranges']):
        _check_candidate_inventory(spec, row)
    output_root = Path(output_root).resolve()
    for spec in specs:
        root = Path(spec['runtime']).resolve()
        require(not output_root.is_relative_to(root), 'Output must be outside every original runtime')
    snapshot = output_root / 'm1' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:12])
    stage = snapshot.parent / ('.staging-' + snapshot.name)
    stage.mkdir(parents=True, exist_ok=False)
    try:
        parts, identities, prepared = [], [], []
        for spec, row in zip(specs, audit['ranges']):
            root = Path(spec['runtime']).resolve()
            chosen = next(c for c in row['candidates'] if c['export'] == row['selected'])
            export = root / 'exports' / row['selected']
            require(runtime_state(root) == audit['runtime_receipts'][spec['key']], 'Runtime changed since preflight')
            require(digest(export / 'manifest.json') == chosen['manifest_sha256'], 'Manifest changed since preflight')
            if progress:
                progress(f'aggregate {spec["key"]}: selected export {row["selected"]}')
            # Frozen export summaries govern sessions; runtime summary replacements must match.
            frozen_runs = {r['run_id']: r for r in read_json(export / 'run_metrics.json')}
            for run in chosen['manifest']['contributing_run_ids']:
                for name in ('summary.json', 'checkpoint.json'):
                    path = root / 'metrics' / run / name
                    if path.exists():
                        require(read_json(path) == frozen_runs[run], f'Runtime metrics changed since export: {run}')
                        break
            per_output = stage / 'per_range' / spec['key']
            summary = prepare_report(export, [root], per_output, progress=progress)
            prepared.append((summary, read_json(per_output / 'distributions.json')))
            parts.append((export, root))
            identities.append({'key': spec['key'], 'range': spec['range'], 'assigned_count': len(chosen['assigned_ids']),
                               'export': row['selected'], 'manifest_sha256': chosen['manifest_sha256'],
                               **{k: chosen['manifest'].get(k) for k in ('schema_version', 'input_fingerprint', 'config_fingerprint', 'schema_fingerprint', 'contributing_run_ids')},
                               'selection_rationale': row['rationale'], 'warnings': chosen['warnings']})
        combined = prepare_combined_report(parts, stage, prepared_reports=prepared, progress=progress)
        validate_aggregates(combined, read_json(stage / 'distributions.json'))
        for spec in specs:
            per = stage / 'per_range' / spec['key']
            validate_aggregates(read_json(per / 'summary.json'), read_json(per / 'distributions.json'))
        require(combined['coverage']['assigned_papers'] == expected_total, 'Combined assignment mismatch')
        distribution = read_json(stage / 'distributions.json')
        for field, values in distribution['source_sizes'].items():
            require(len(values) == combined['source'][field + '_sample_count'], 'Distribution sample count mismatch')
            mean = combined['source']['mean_' + field]
            require((mean is None and not values) or
                    (bool(values) and mean is not None and math.isclose(sum(values) / len(values), mean)),
                    'Distribution mean mismatch')
        for spec, row in zip(specs, audit['ranges']):
            _check_candidate_inventory(spec, row)
            require(runtime_state(Path(spec['runtime']).resolve()) == audit['runtime_receipts'][spec['key']], 'Runtime changed during aggregation')
            chosen = next(c for c in row['candidates'] if c['export'] == row['selected'])
            export = Path(spec['runtime']) / 'exports' / row['selected']
            require(digest(export / 'manifest.json') == chosen['manifest_sha256'], 'Manifest changed')
            for name, checksum in chosen['manifest']['checksums'].items():
                if progress:
                    progress(f'final input verification {spec["key"]}: {name}')
                require(digest(export / name) == checksum, 'Export changed during aggregation')
        atomic_json(stage / 'audit.json', audit)
        (stage / 'metric_dictionary.md').write_text((Path(__file__).parents[2] / 'docs/m1-metric-dictionary.md').read_text(), encoding='utf8')
        statistical_checksums = {p.relative_to(stage).as_posix(): digest(p)
                                 for p in stage.rglob('*') if p.is_file() and p.name != 'audit.json'}
        atomic_json(stage / 'provenance.json', {'output_checksums': statistical_checksums,'generated_at_utc': datetime.now(timezone.utc).isoformat(),
                    **environment(code_root), 'ranges': identities,
                    'missing_metric_run_ids': combined['provenance']['run_ids_without_local_resources'],
                    'limitations': combined['limitations']})
        checksums = {p.relative_to(stage).as_posix(): digest(p) for p in stage.rglob('*') if p.is_file()}
        # Copy/readback works on Drive/FUSE; completion is written last.
        if progress:
            progress(f'publish: copy and readback {len(checksums)} aggregate files')
        shutil.copytree(stage, snapshot)
        for name, checksum in checksums.items():
            require(digest(snapshot / name) == checksum, f'Publication readback failed: {name}')
        for spec, row in zip(specs, audit['ranges']):
            _check_candidate_inventory(spec, row)
        atomic_json(snapshot / 'complete.json', {'checksums': checksums, 'complete': True})
        verify_snapshot(snapshot)
        return snapshot
    except BaseException:
        if snapshot.exists():
            (snapshot / 'complete.json').unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(stage)


def handoff(snapshot, destination, *, max_bytes=10_000_000):
    """Explicit local copy of reviewed aggregates. Never overwrite or touch git."""
    snapshot, destination = Path(snapshot), Path(destination)
    marker = verify_snapshot(snapshot)
    files = ['summary.json', 'distributions.json', 'provenance.json', 'metric_dictionary.md']
    files += [f'per_range/{key}/{name}' for key in RANGES
              for name in ('summary.json', 'distributions.json')]
    require(set(files) <= set(marker['checksums']), 'Unverified handoff file')
    payload = {name: (snapshot / name).read_bytes() for name in files}
    for name, data in payload.items():
        require(hashlib.sha256(data).hexdigest() == marker['checksums'][name],
                f'Handoff input changed after verification: {name}')
    require(sum(map(len, payload.values())) <= max_bytes, 'Handoff too large; review chart inputs before publishing')
    for name, data in payload.items():
        text = data.decode('utf8')
        require(not re.search(r'(/content/|/home/|/Users/|drive\.google\.com|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:api[_-]?key|access_token|secret)\s*[\"\x27]?\s*[:=])', text, re.I),
                f'Potential private content in {name}; inspect and sanitize upstream')
    require(not destination.exists(), 'Handoff destination already exists; choose a new directory')
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / ('.handoff-' + uuid.uuid4().hex)
    try:
        staging.mkdir()
        for name, data in payload.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            require(digest(path) == marker['checksums'][name], 'Handoff readback failed')
        # mkdir is the no-overwrite guard even if another process created destination.
        destination.mkdir()
        try:
            for name in files:
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(staging / name, target)
                require(digest(target) == marker['checksums'][name], 'Handoff copy verification failed')
        except BaseException:
            shutil.rmtree(destination)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return files
