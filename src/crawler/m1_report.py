"""Prepare reproducible, small M1 report inputs from a frozen crawler export.

The export is authoritative for dataset counts. Runtime roots contribute only
per-session performance data; they are never merged into the dataset ledger.
"""

import argparse
import csv
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import pyarrow.parquet as pq

from .storage import atomic_json, digest


def _rows(path):
    with path.open(newline='', encoding='utf8') as stream:
        return list(csv.DictReader(stream))


def _numbers(rows, field):
    return [_measurement(row[field], field) for row in rows if row.get(field) not in (None, '')]


def _measurement(value, field):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f'Invalid nonnegative measurement: {field}')
    return number


def _wait_evidence(directory, run_id, receipt):
    """Historical summaries are cumulative, never report-ready wait measurements.

    Exact complete-log coverage must be attested in the frozen session receipt.
    Current historical receipts lack this contract, so their waits remain null.
    """
    empty = {'arxiv': {'pacing_seconds': None, 'rate_limit_seconds': None},
             's2': {'pacing_seconds': None, 'rate_limit_seconds': None},
             'total_rate_limit_seconds': None, 'effective_crawler_seconds': None}
    coverage = receipt.get('wait_events_coverage') or {}
    if not isinstance(coverage, dict):
        coverage = {}
    path = directory.parent.parent / 'logs' / run_id / 'events.jsonl' if directory else None
    if (not path or not path.is_file() or receipt.get('incomplete') is not False
            or coverage.get('complete') is not True or coverage.get('unit') != 'seconds'
            or type(coverage.get('event_count')) is not int
            or coverage.get('sha256') != digest(path)):
        return empty, 'unverified: missing complete frozen wait-event coverage'
    totals = {service: {'pacing_seconds': 0., 'rate_limit_seconds': 0.} for service in ('arxiv', 's2')}
    pending = set()
    count = 0
    last_elapsed = -1.
    try:
        with path.open(encoding='utf8') as stream:
            for line in stream:
                event = json.loads(line)
                if not isinstance(event, dict):
                    return empty, 'unverified: malformed wait log'
                count += 1
                elapsed = _measurement(event['elapsed_seconds'], 'wait event elapsed_seconds')
                if event.get('run_id') != run_id or elapsed < last_elapsed:
                    return empty, 'unverified: event identity/order mismatch'
                last_elapsed = elapsed
                kind = event.get('event')
                if kind not in ('waiting', 'wait_end'):
                    continue
                service, category = event.get('service'), event.get('wait_category')
                if service not in totals or category not in ('pacing', 'rate_limit'):
                    return empty, 'unverified: unknown wait service/category'
                key = json.dumps([service, category, event.get('job'), event.get('jobs'), event.get('reason')], sort_keys=True)
                if kind == 'waiting':
                    if key in pending:
                        return empty, 'unverified: ambiguous concurrent wait identity'
                    pending.add(key)
                else:
                    if key not in pending:
                        return empty, 'unverified: unmatched or duplicate wait end'
                    pending.remove(key)
                    totals[service][category + '_seconds'] += _measurement(event['seconds'], 'wait seconds')
    except (KeyError, TypeError, ValueError, OverflowError):
        return empty, 'unverified: malformed wait log'
    if pending or count != coverage['event_count']:
        return empty, 'unverified: incomplete wait log'
    return {**totals, 'total_rate_limit_seconds': sum(t['rate_limit_seconds'] for t in totals.values()),
            'effective_crawler_seconds': None}, 'verified complete wait events; summed worker waits, not wall time'


def _mean(values):
    return sum(values) / len(values) if values else None


def _iso(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def prepare_report(export_dir, runtime_roots, output_dir, *, scan_storage=False, progress=None):
    """Validate one export and write aggregate-only report inputs.

    Multiple runtime roots may contain copies of the same run; run_id is the
    deduplication key. The first root is canonical for optional final disk size.
    """
    if progress:
        progress('single-range: verify export and aggregate')
    export_dir = Path(export_dir)
    runtime_roots = list(dict.fromkeys(Path(root) for root in runtime_roots))
    output_dir = Path(output_dir)
    manifest = json.loads((export_dir / 'manifest.json').read_text(encoding='utf8'))
    if manifest.get('schema_version') != 3:
        raise ValueError('Expected a schema 3 export; create a fresh export')
    for name, expected in manifest['checksums'].items():
        if progress:
            progress(f'single-range checksum: {name}')
        if Path(name).name != name or digest(export_dir / name) != expected:
            raise ValueError(f'Export checksum mismatch: {name}')

    papers = _rows(export_dir / 'paper_metrics.csv')
    versions = _rows(export_dir / 'version_metrics.csv')
    if versions and 'metadata_status' not in versions[0]:
        raise ValueError('version_metrics.csv lacks metadata_status; create a fresh export')
    snapshots = pq.read_table(export_dir / 'reference_snapshots.parquet').to_pylist()
    version_snapshots = [row for row in snapshots if row['version'] > 0]
    valid_refs = [row['reference_count'] for row in version_snapshots
                  if row['status'] == 'succeeded' and row['reference_count'] is not None]
    paper_reference_counts = _numbers(
        [row for row in papers if row.get('metadata_exported') == 'True'],
        'reference_count')
    source_sizes = {field: _numbers(versions, field)
                    for field in ('compressed_bytes', 'unpacked_bytes', 'kept_bytes')}
    source_status = Counter(row['source_status'] for row in versions)
    metadata_status = Counter(row.get('metadata_status', 'unknown') for row in versions)
    ref_status = Counter(row['status'] for row in version_snapshots)
    discovery_status = Counter(row['discovery_status'] for row in papers)

    frozen = json.loads((export_dir / 'run_metrics.json').read_text(encoding='utf8'))
    runs = {row['run_id']: row for row in frozen if row.get('run_id')}
    if len(runs) != len([r for r in frozen if r.get('run_id')]):
        raise ValueError('Duplicate run IDs in frozen metrics')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]+', run_id) for run_id in runs):
        raise ValueError('Unsafe metrics run ID')
    allowed_run_ids = set(manifest.get('contributing_run_ids') or runs)
    runs = {run_id: row for run_id, row in runs.items() if run_id in allowed_run_ids}
    run_dirs = {}
    ignored_run_ids = set()
    for root in runtime_roots:
        for directory in sorted((root / 'metrics').glob('*')):
            if not directory.is_dir():
                continue
            summary_path = directory / 'summary.json'
            checkpoint_path = directory / 'checkpoint.json'
            path = summary_path if summary_path.exists() else checkpoint_path
            if not path.exists():
                continue
            row = json.loads(path.read_text(encoding='utf8'))
            run_id = row.get('run_id')
            if run_id and run_id not in allowed_run_ids:
                ignored_run_ids.add(run_id)
            if not run_id or run_id not in allowed_run_ids:
                continue
            if run_id in run_dirs:
                previous = run_dirs[run_id]
                previous_path = previous / ('summary.json' if (previous / 'summary.json').exists()
                                            else 'checkpoint.json')
                if digest(previous_path) != digest(path):
                    raise ValueError(f'Conflicting copies of metrics run {run_id}')
                continue
            if run_id not in runs or row != runs[run_id]:
                raise ValueError(f'Runtime receipt differs from frozen export: {run_id}')
            run_dirs[run_id] = directory
    wall = [_measurement(row['wall_seconds'], 'wall_seconds') for row in runs.values()
            if row.get('wall_seconds') is not None]
    peaks = [_measurement(row['rss_peak_bytes'], 'rss_peak_bytes') for row in runs.values()
             if row.get('rss_peak_bytes') is not None]
    scopes = {row.get('disk_measurement_scope') for row in runs.values()
              if row.get('disk_observed_peak_bytes') is not None}
    disk_peaks = [_measurement(row['disk_observed_peak_bytes'], 'disk_observed_peak_bytes') for row in runs.values()
                  if row.get('disk_observed_peak_bytes') is not None]

    rss_area = 0.0
    rss_duration = 0.0
    per_paper = defaultdict(float)
    discovery_spans = []
    invalid_discovery_logs = []
    resource_runs = set()
    resource_samples = 0
    assigned_ids = {row['arxiv_id'] for row in papers}
    waits, wait_evidence = {}, {}
    for run_id, directory in run_dirs.items():
        resources = directory / 'resources.csv'
        if resources.exists():
            with resources.open(newline='', encoding='utf8') as stream:
                previous = None
                usable = False
                for sample in csv.DictReader(stream):
                    elapsed = _measurement(sample['elapsed_seconds'], 'resource elapsed_seconds')
                    rss = _measurement(sample['rss_bytes'], 'resource rss_bytes')
                    if sample.get('disk_bytes') not in (None, ''):
                        _measurement(sample['disk_bytes'], 'resource disk_bytes')
                    resource_samples += 1
                    if previous:
                        duration = elapsed - previous[0]
                        if duration <= 0:
                            raise ValueError('Resource elapsed_seconds must strictly increase')
                        rss_area += previous[1] * duration
                        rss_duration += duration
                        usable = True
                    previous = (elapsed, rss)
                if usable:
                    resource_runs.add(run_id)
        paper_file = directory / 'paper_metrics.csv'
        if paper_file.exists():
            seen_papers = set()
            for row in _rows(paper_file):
                if (row['arxiv_id'] not in assigned_ids or row.get('run_id') != run_id
                        or row['arxiv_id'] in seen_papers):
                    raise ValueError('Invalid or duplicate paper timing identity')
                seen_papers.add(row['arxiv_id'])
                per_paper[row['arxiv_id']] += _measurement(row['elapsed_seconds'], 'paper elapsed_seconds')
        log_file = directory.parent.parent / 'logs' / run_id / 'events.jsonl'
        if log_file.exists():
            lower = upper = None
            valid_discovery_log = True
            with log_file.open(encoding='utf8') as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValueError('Event must be an object')
                        jobs = event.get('jobs') or [event.get('job')]
                        if any(job and len(job) >= 3 and job[2] == 'discovery' for job in jobs):
                            value = _measurement(event['elapsed_seconds'], 'discovery elapsed_seconds')
                            lower = value if lower is None else min(lower, value)
                            upper = value if upper is None else max(upper, value)
                    except (KeyError, TypeError, ValueError, OverflowError):
                        valid_discovery_log = False
                        break
            if not valid_discovery_log:
                invalid_discovery_logs.append(run_id)
            elif lower is not None:
                discovery_spans.append(upper - lower)

    starts = [_iso(row.get('started_at')) for row in runs.values()]
    ends = [_iso(row.get('finished_at') or row.get('last_sample_at')) for row in runs.values()]
    starts = [value for value in starts if value is not None]
    ends = [value for value in ends if value is not None]
    if starts and ends and max(ends) < min(starts):
        raise ValueError('Negative calendar elapsed time')
    active_wall = sum(wall) if wall else None
    final_data_bytes = None
    if scan_storage:
        if not runtime_roots:
            raise ValueError('A canonical runtime root is required for a storage scan')
        data_root = runtime_roots[0] / 'data'
        if not data_root.is_dir():
            raise ValueError(f'Canonical runtime has no data directory: {data_root}')
        final_data_bytes = sum(path.stat().st_size for path in data_root.rglob('*')
                               if path.is_file())

    assigned = manifest['assigned_ids']
    export_logical_bytes = sum(path.stat().st_size for path in export_dir.iterdir()
                               if path.is_file())
    def rate(numerator, denominator):
        return numerator / denominator if numerator is not None and denominator else None
    for run_id, receipt in runs.items():
        waits[run_id], wait_evidence[run_id] = _wait_evidence(run_dirs.get(run_id), run_id, receipt)
    waits_complete = bool(runs) and all(reason.startswith('verified') for reason in wait_evidence.values())
    def wait_total(service, field):
        return sum(w[service][field] for w in waits.values()) if waits_complete else None
    total_rl = sum(w['total_rate_limit_seconds'] for w in waits.values()) if waits_complete else None
    wall_run_ids = sorted(run_id for run_id, row in runs.items() if row.get('wall_seconds') is not None)
    incomplete_wall_runs = sorted(run_id for run_id, row in runs.items() if row.get('incomplete') is True)
    wall_complete = bool(runs) and len(wall_run_ids) == len(runs) and not incomplete_wall_runs
    output = {
        'provenance': {'export_run_id': manifest.get('run_id'),
                       'export_manifest_sha256': digest(export_dir / 'manifest.json'),
                       'run_ids': sorted(runs), 'runtime_roots_count': len(runtime_roots),
                       'ignored_run_ids_not_in_export': sorted(ignored_run_ids),
                       'run_ids_without_local_resources': sorted(set(runs) - resource_runs),
                       'run_ids_with_local_receipts': sorted(run_dirs),
                       'run_ids_with_resource_intervals': sorted(resource_runs),
                       'wait_event_evidence': wait_evidence,
                       'run_ids_with_invalid_discovery_logs': sorted(invalid_discovery_logs),
                       'historical_wait_summary_scope': 'Unverified cumulative values remain only in frozen run_metrics.json'},
        'coverage': {'assigned_papers': assigned, 'exported_papers': manifest['papers'],
                     'paper_export_rate': rate(manifest['papers'], assigned),
                     'discovery_status': dict(discovery_status),
                     'metadata_versions_total': len(versions),
                     'metadata_versions_succeeded': metadata_status['succeeded'],
                     'metadata_version_success_rate': rate(metadata_status['succeeded'], len(versions)),
                     'metadata_status': dict(metadata_status),
                     'source_versions_total': len(versions),
                     'source_coverage_rate': rate(source_status['succeeded'] + source_status['no_tex'], len(versions)),
                     'tex_availability_rate': rate(source_status['succeeded'], len(versions)),
                     'source_status': dict(source_status),
                     'reference_versions_total': len(version_snapshots),
                     'reference_versions_succeeded': ref_status['succeeded'],
                     'reference_version_success_rate': rate(ref_status['succeeded'], len(version_snapshots)),
                     'reference_status': dict(ref_status)},
        'source': {f'mean_{field}': _mean(values) for field, values in source_sizes.items()}
                  | {f'{field}_sample_count': len(values) for field, values in source_sizes.items()},
        'references': {'mean_per_successful_version': _mean(valid_refs),
                       'successful_version_sample_count': len(valid_refs),
                       'mean_paper_union_with_snapshot': _mean(paper_reference_counts),
                       'paper_union_sample_count': len(paper_reference_counts),
                       'legacy_snapshots_excluded': len(snapshots) - len(version_snapshots),
                       'paper_union_rows_with_arxiv_id': manifest['references']},
        'performance': {'sessions': len(runs), 'active_wall_seconds': active_wall,
                        'wall_time_measured_sessions': len(wall_run_ids),
                        'wall_time_measured_run_ids': wall_run_ids,
                        'wall_time_missing_run_ids': sorted(set(runs) - set(wall_run_ids)),
                        'wall_time_coverage_complete': wall_complete,
                        'wall_time_incomplete_run_ids': incomplete_wall_runs,
                        'resource_sample_count': resource_samples,
                        'mean_active_seconds_per_assigned_paper':
                            active_wall / assigned if wall_complete and assigned else None,
                        'calendar_elapsed_seconds': (max(ends) - min(starts)).total_seconds()
                            if starts and ends else None,
                        'rss_peak_bytes': max(peaks) if peaks else None,
                        'rss_time_weighted_mean_bytes': rss_area / rss_duration if rss_duration else None,
                        'rss_sampled_seconds': rss_duration,
                        'disk_observed_peak_bytes': max(disk_peaks) if len(scopes) == 1 and disk_peaks else None,
                        'disk_peak_scope': next(iter(scopes)) if len(scopes) == 1 else None,
                        'final_data_logical_bytes': final_data_bytes,
                        'export_snapshot_logical_bytes': export_logical_bytes,
                        'paper_observed_span_mean_seconds': _mean(list(per_paper.values())),
                        'paper_observed_span_sample_count': len(per_paper),
                        'discovery_observed_span_seconds': sum(discovery_spans) if discovery_spans else None,
                        'api_wait_seconds': {
                            'arxiv': {'pacing_seconds': wait_total('arxiv', 'pacing_seconds'), 'rate_limit_seconds': wait_total('arxiv', 'rate_limit_seconds')},
                            's2': {'pacing_seconds': wait_total('s2', 'pacing_seconds'), 'rate_limit_seconds': wait_total('s2', 'rate_limit_seconds')},
                            'total_rate_limit_seconds': total_rl,
                            'effective_crawler_seconds': None,
                        },
                        'api_wait_coverage_complete': waits_complete,
                        'effective_crawler_throughput_per_hour': None},
        'limitations': [
            'Version reference correspondence with arXiv revisions is unverified.',
            'Source unpacked_bytes includes all archive members; kept_bytes includes only .tex/.bib.',
            'Session disk peak is touched-path logical bytes, not historical whole-dataset peak.',
            'Canonical data tree size includes retained caches/history and is a final-state measurement, not peak usage.',
            'Per-paper observed spans may include waiting and overlap across workers; session-wall / assigned is available only with complete wall-time coverage.',
            'Discovery observed span may include waits and concurrent S2 work; malformed optional logs are excluded and flagged in provenance.',
            'RSS peaks are sampled; only positive resource intervals contribute to the weighted mean.',
            'active_wall_seconds sums measured sessions/checkpoints only; the per-assigned mean is null if wall times are missing or a contributing session is explicitly incomplete.',
            'Historical wait summaries may recursively accumulate earlier sessions; they are not report-ready measurements.',
            'Wait totals require complete frozen event coverage and cannot be subtracted from wall time to estimate compute time.',
        ],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_json(output_dir / 'summary.json', output)
    atomic_json(output_dir / 'distributions.json', {
        'source_sizes': source_sizes,
        'references_per_successful_version': valid_refs,
        'paper_observed_spans_seconds': list(per_paper.values()),
    })
    return output


def prepare_combined_report(parts, output_dir, *, scan_storage=False, prepared_reports=None, progress=None):
    """Combine disjoint, independently exported ranges without merging ledgers."""
    from tempfile import TemporaryDirectory

    if len(parts) < 2:
        raise ValueError('At least two export/runtime pairs are required')
    if prepared_reports is not None and len(prepared_reports) != len(parts):
        raise ValueError('Prepared report count mismatch')
    summaries = []
    distributions = []
    all_ids = set()
    run_ids = set()
    starts, ends = [], []
    for index, (export_dir, runtime_root) in enumerate(parts):
        export_dir, runtime_root = Path(export_dir), Path(runtime_root)
        # Validate before publishing any combined report file.
        if prepared_reports is None:
            with TemporaryDirectory() as temporary:
                summary = prepare_report(export_dir, [runtime_root], temporary,
                                         scan_storage=scan_storage, progress=progress)
                distribution = json.loads((Path(temporary) / 'distributions.json').read_text())
        else:
            summary, distribution = prepared_reports[index]
            if summary['provenance']['export_manifest_sha256'] != digest(export_dir / 'manifest.json'):
                raise ValueError('Prepared report manifest identity mismatch')
        if progress:
            progress(f'combined: part {index + 1}/{len(parts)}; reused={prepared_reports is not None}')
        rows = _rows(export_dir / 'paper_metrics.csv')
        paper_ids = [row['arxiv_id'] for row in rows]
        if len(paper_ids) != len(set(paper_ids)) or len(set(paper_ids)) != summary['coverage']['assigned_papers']:
            raise ValueError(f'Export does not enumerate its full assigned range: {export_dir}')
        overlap = all_ids.intersection(paper_ids)
        if overlap:
            raise ValueError(f'Overlapping arXiv IDs across exports: {sorted(overlap)[:5]}')
        all_ids.update(paper_ids)
        runs = set(summary['provenance']['run_ids'])
        if run_ids.intersection(runs):
            raise ValueError(f'Duplicate crawler run IDs across exports: {sorted(run_ids & runs)}')
        run_ids.update(runs)
        for row in json.loads((export_dir / 'run_metrics.json').read_text()):
            if row.get('run_id') not in runs:
                continue
            start = _iso(row.get('started_at'))
            end = _iso(row.get('finished_at') or row.get('last_sample_at'))
            if start is not None:
                starts.append(start)
            if end is not None:
                ends.append(end)
        summaries.append(summary)
        distributions.append(distribution)

    def total_at(*keys):
        values = [item for summary in summaries
                  if (item := _get(summary, keys)) is not None]
        return sum(values) if values else None

    def weighted_mean(mean_key, count_key, section):
        count = total_at(section, count_key)
        if not count:
            return None
        return sum(summary[section][mean_key] * summary[section][count_key]
                   for summary in summaries if summary[section][count_key]) / count

    def combined_status(key):
        result = Counter()
        for summary in summaries:
            result.update(summary['coverage'][key])
        return dict(result)

    def ratio(numerator, denominator):
        return numerator / denominator if numerator is not None and denominator else None

    coverage = {
        key: total_at('coverage', key) for key in (
            'assigned_papers', 'exported_papers', 'metadata_versions_total',
            'metadata_versions_succeeded', 'source_versions_total',
            'reference_versions_total', 'reference_versions_succeeded')
    }
    for key in ('discovery_status', 'metadata_status', 'source_status', 'reference_status'):
        coverage[key] = combined_status(key)
    coverage['paper_export_rate'] = ratio(coverage['exported_papers'], coverage['assigned_papers'])
    coverage['metadata_version_success_rate'] = ratio(
        coverage['metadata_versions_succeeded'], coverage['metadata_versions_total'])
    coverage['source_coverage_rate'] = ratio(
        coverage['source_status'].get('succeeded', 0) + coverage['source_status'].get('no_tex', 0),
        coverage['source_versions_total'])
    coverage['tex_availability_rate'] = ratio(
        coverage['source_status'].get('succeeded', 0), coverage['source_versions_total'])
    coverage['reference_version_success_rate'] = ratio(
        coverage['reference_versions_succeeded'], coverage['reference_versions_total'])

    source = {}
    for field in ('compressed_bytes', 'unpacked_bytes', 'kept_bytes'):
        source[f'{field}_sample_count'] = total_at('source', f'{field}_sample_count')
        source[f'mean_{field}'] = weighted_mean(
            f'mean_{field}', f'{field}_sample_count', 'source')
    references = {
        key: total_at('references', key) for key in (
            'successful_version_sample_count', 'paper_union_sample_count',
            'legacy_snapshots_excluded', 'paper_union_rows_with_arxiv_id')
    }
    for mean_key, count_key in (
        ('mean_per_successful_version', 'successful_version_sample_count'),
        ('mean_paper_union_with_snapshot', 'paper_union_sample_count'),
    ):
        references[mean_key] = weighted_mean(mean_key, count_key, 'references')

    performance = {
        key: total_at('performance', key) for key in (
            'sessions', 'active_wall_seconds', 'rss_sampled_seconds',
            'final_data_logical_bytes', 'export_snapshot_logical_bytes',
            'paper_observed_span_sample_count', 'discovery_observed_span_seconds',
            'wall_time_measured_sessions', 'resource_sample_count')
    }
    performance['wall_time_coverage_complete'] = all(s['performance']['wall_time_coverage_complete'] for s in summaries)
    for field in ('wall_time_measured_run_ids', 'wall_time_missing_run_ids', 'wall_time_incomplete_run_ids'):
        performance[field] = sorted(run for s in summaries for run in s['performance'][field])
    performance['mean_active_seconds_per_assigned_paper'] = (
        ratio(performance['active_wall_seconds'], coverage['assigned_papers'])
        if performance['wall_time_coverage_complete'] else None)
    performance['calendar_elapsed_seconds'] = (
        (max(ends) - min(starts)).total_seconds() if starts and ends else None)
    for key in ('rss_peak_bytes',):
        values = [s['performance'][key] for s in summaries if s['performance'][key] is not None]
        performance[key] = max(values) if values else None
    rss_seconds = performance['rss_sampled_seconds']
    performance['rss_time_weighted_mean_bytes'] = (
        sum(s['performance']['rss_time_weighted_mean_bytes'] * s['performance']['rss_sampled_seconds']
            for s in summaries if s['performance']['rss_time_weighted_mean_bytes'] is not None)
        / rss_seconds if rss_seconds else None)
    performance['paper_observed_span_mean_seconds'] = weighted_mean(
        'paper_observed_span_mean_seconds', 'paper_observed_span_sample_count', 'performance')
    scopes = {s['performance']['disk_peak_scope'] for s in summaries
              if s['performance']['disk_observed_peak_bytes'] is not None}
    peaks = [s['performance']['disk_observed_peak_bytes'] for s in summaries
             if s['performance']['disk_observed_peak_bytes'] is not None]
    performance['disk_peak_scope'] = next(iter(scopes)) if len(scopes) == 1 else None
    performance['disk_observed_peak_bytes'] = max(peaks) if len(scopes) == 1 and peaks else None

    combined_distributions = {
        key: [value for distribution in distributions for value in distribution[key]]
        for key in ('references_per_successful_version', 'paper_observed_spans_seconds')
    }
    combined_distributions['source_sizes'] = {
        field: [value for distribution in distributions for value in distribution['source_sizes'][field]]
        for field in ('compressed_bytes', 'unpacked_bytes', 'kept_bytes')
    }
    output = {
        'provenance': {
            'parts': [dict(export_run_id=s['provenance']['export_run_id'],
                           export_manifest_sha256=s['provenance']['export_manifest_sha256'],
                           assigned_papers=s['coverage']['assigned_papers'],
                           run_ids=s['provenance']['run_ids']) for s in summaries],
            'run_ids': sorted(run_ids),
            'run_ids_with_resource_intervals': sorted(run for s in summaries for run in s['provenance']['run_ids_with_resource_intervals']),
            'run_ids_without_local_resources': sorted({run_id for s in summaries
                for run_id in s['provenance']['run_ids_without_local_resources']}),
        },
        'coverage': coverage, 'source': source, 'references': references,
        'performance': performance,
        'limitations': summaries[0]['limitations'] + [
            'Independent runtime ledgers were not merged; aggregate counts use non-overlapping assigned ID sets.',
            'Summed active wall time is total session time across runtimes and may include concurrent sessions.',
            'Observed disk peaks are per-runtime maxima, not a combined historical peak.',
        ],
    }
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_json(output_dir / 'summary.json', output)
    atomic_json(output_dir / 'distributions.json', combined_distributions)
    return output


def _get(mapping, keys):
    for key in keys:
        mapping = mapping[key]
    return mapping


def main():
    parser = argparse.ArgumentParser(description='Prepare small, reproducible M1 report inputs')
    parser.add_argument('--export', type=Path)
    parser.add_argument('--runtime', type=Path, action='append', default=[])
    parser.add_argument('--part', nargs=2, action='append', metavar=('EXPORT', 'RUNTIME'),
                        help='One independent export and its runtime; repeat for disjoint ranges')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--scan-storage', action='store_true',
                        help='Scan logical bytes under each selected runtime/data directory')
    args = parser.parse_args()
    if args.part:
        if args.export or args.runtime:
            parser.error('--part cannot be combined with --export/--runtime')
        result = prepare_combined_report(args.part, args.output,
                                         scan_storage=args.scan_storage)
    else:
        if not args.export:
            parser.error('--export is required unless --part is used')
        result = prepare_report(args.export, args.runtime, args.output,
                                scan_storage=args.scan_storage)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
