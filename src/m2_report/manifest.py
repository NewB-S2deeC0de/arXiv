"""Event-only manifest adapter. Large arrays/maps are scanned, never materialized."""
from pathlib import Path
import math
import ijson
from .common import ReportError, need, number

SCALARS = {'schema_version', 'parser_version', 'generated_at', 'started_at', 'limit',
           'papers_total', 'papers_processed', 'empty_versions', 'read_only_m1',
           'parser_policy.include_partial', 'parser_policy.policy_fingerprint',
           'resume.requested', 'resume.effective', 'resume.disabled_reason',
           'validation.ok', 'validation.publications_checked',
           'audit.schema_version', 'audit.publications',
           'timing.elapsed_seconds', 'timing.average_seconds_per_publication',
           'memory.peak_rss_bytes', 'storage.output_bytes', 'storage.parts_bytes',
           'fingerprints.input', 'fingerprints.config', 'fingerprints.schema'}
SCALARS |= {f'versions.{k}' for k in ('versions_total','versions_parsed','versions_empty','versions_partial','versions_pending','versions_failed','missing','gather_failed')}
SCALARS |= {f'{group}.{key}' for group, keys in {
    'elements': ('before_dedup','after_dedup','deduplicated'),
    'bibtex': ('before_dedup','after_dedup','deduplicated','unexportable','unresolved'),
    'quality': ('citations_unresolved','bibtex_conflicts','bibtex_conflict_fields','bibtex_unexportable','bibtex_unresolved'),
    'software': ('python','pyarrow','platform','parser'),
    'validation.rows': ('elements','hierarchy','bibtex'),
}.items() for key in keys}
SCALARS |= {f'outputs.{key}.{field}' for key in ('elements','hierarchy','bibtex','coverage.csv','bibtex_audit.json','errors.json','checkpoint.json') for field in ('rows','sha256','bytes')}
CONTAINERS = {''} | {p.rsplit('.',1)[0] for p in SCALARS if '.' in p} | {'outputs','parser_policy','validation'}


def stream_manifest(path):
    """Support baseline manifest schema 1/parser 1.0.0, keyed outputs adapter.

    No ``items`` over map objects; retained state is bounded by the fixed whitelist.
    Duplicate keys in critical containers fail closed, including dotted filenames.
    """
    result = {}; seen = {}; counts = {'errors': 0, 'validation.errors': 0, 'validation.warnings': 0}
    try:
        with Path(path).open('rb') as stream:
            first = True
            for prefix, event, value in ijson.parse(stream, use_float=True):
                if first:
                    need(prefix == '' and event == 'start_map', 'manifest_not_object'); first = False
                if event == 'map_key' and prefix in CONTAINERS:
                    names = seen.setdefault(prefix, set())
                    need(value not in names, 'duplicate_critical_manifest_key')
                    need(len(names) < 128, 'manifest_container_budget')
                    names.add(value)
                if prefix in counts and event not in ('start_array','end_array'):
                    raise ReportError('manifest_diagnostics_not_array')
                if prefix.endswith('.item') and prefix[:-5] in counts and event in ('start_map','string','number','boolean','null','start_array'):
                    counts[prefix[:-5]] += 1
                if event == 'number':
                    need(type(value) in (int,float) and math.isfinite(value),'nonfinite_manifest_number')
                    if prefix in SCALARS: number(value)
                if prefix in SCALARS:
                    need(event not in ('start_map','start_array'), 'manifest_scalar_type')
                    if event in ('string','number','boolean','null'):
                        need(not isinstance(value,str) or len(value) <= 65536, 'manifest_scalar_budget')
                        result[prefix] = value
    except (ijson.JSONError, UnicodeError, OverflowError) as exc:
        raise ReportError('malformed_manifest') from exc
    need(result.get('schema_version') == 1 and type(result.get('schema_version')) is int, 'unsupported_manifest_schema')
    need(result.get('parser_version') == '1.0.0', 'unsupported_parser_version')
    need(type(result.get('parser_policy.include_partial')) is bool, 'unknown_partial_policy')
    need(result.get('validation.ok') is True, 'manifest_validation_not_ok')
    result['diagnostic_counts'] = counts
    return result
