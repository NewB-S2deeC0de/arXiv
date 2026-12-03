"""Small strict primitives and the baseline C1 contract, without pipeline imports."""
from __future__ import annotations
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import pyarrow as pa

class ReportError(ValueError):
    """Sanitized code-only failure; raw content and paths never enter public output."""


def need(ok, code):
    if not ok:
        raise ReportError(code)


def number(x, *, integer=False, optional=False):
    if optional and x is None:
        return None
    need(type(x) in ((int,) if integer else (int, float)), 'invalid_numeric_type')
    need(math.isfinite(x) and x >= 0, 'invalid_numeric_value')
    return x


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def hexhash(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def receipt(path):
    p = Path(path)
    if not p.exists():
        return None
    need(p.is_file(), 'not_regular_file')
    s = p.stat()
    return {'bytes': s.st_size, 'mtime_ns': s.st_mtime_ns, 'device': s.st_dev, 'inode': s.st_ino}


def strict_load(path, max_bytes=2_000_000):
    need(Path(path).stat().st_size <= max_bytes, 'small_receipt_budget_exceeded')
    def pairs(items):
        d = {}
        for k, v in items:
            need(k not in d, 'duplicate_json_key')
            d[k] = v
        return d
    def bad(_):
        raise ReportError('nonfinite_json')
    try:
        obj = json.loads(Path(path).read_bytes(), object_pairs_hook=pairs, parse_constant=bad)
        validate_finite(obj)
        return obj
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ReportError('malformed_json') from exc


def validate_finite(obj):
    if isinstance(obj, dict):
        for v in obj.values(): validate_finite(v)
    elif isinstance(obj, list):
        for v in obj: validate_finite(v)
    elif type(obj) is float:
        need(math.isfinite(obj), 'nonfinite_json')


def write_json(path, obj):
    validate_finite(obj)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n', encoding='utf8')


def privacy(text):
    """Text policy for controlled Markdown and individual JSON strings."""
    patterns = [r'(?:^|[\s\"\'])/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+', r'[A-Za-z]:\\',
                r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', r'gh[pousr]_[A-Za-z0-9]{20,}',
                r'(?i)(?:api_key|access_token|authorization)\s*[=:]\s*["\x27]?[A-Za-z0-9_-]{12,}',
                r'\b\d{4}\.\d{4,5}(?:v\d+)?\b']
    need(not any(re.search(p, text) for p in patterns), 'private_content_in_public_output')


KINDS = ('document', 'heading', 'paragraph', 'list', 'item', 'sentence', 'block_formula', 'figure')
SCHEMAS = {
    'elements': pa.schema([pa.field('element_id', pa.string(), False), pa.field('arxiv_id', pa.string(), False), pa.field('kind', pa.string()), pa.field('content', pa.string())]),
    'hierarchy': pa.schema([pa.field('arxiv_id', pa.string(), False), pa.field('version', pa.int64()), pa.field('element_id', pa.string(), False), pa.field('parent_id', pa.string(), False)]),
    'bibtex': pa.schema([pa.field('arxiv_id', pa.string(), False), pa.field('citation_key', pa.string(), False), pa.field('entry_type', pa.string()), pa.field('title', pa.string()), pa.field('authors', pa.list_(pa.string())), pa.field('year', pa.int64()), pa.field('doi', pa.string()), pa.field('journal', pa.string()), pa.field('url', pa.string())]),
}
COUNTERS = ('versions_total', 'versions_parsed', 'versions_empty', 'versions_partial', 'versions_pending', 'versions_failed', 'missing', 'gather_failed', 'elements_before', 'elements_after', 'bibtex_before', 'bibtex_after', 'bibtex_duplicates', 'bibtex_unexportable', 'bibtex_unresolved', 'citations_unresolved', 'bibtex_conflicts', 'bibtex_conflict_fields')
FILES = ('elements.parquet', 'hierarchy.parquet', 'bibtex.parquet', 'coverage.csv', 'manifest.json', 'errors.json', 'checkpoint.json', 'bibtex_audit.json')


def coverage(path, expected_ids, *, approved_partial=False):
    result = {}
    with Path(path).open(newline='', encoding='utf8') as stream:
        reader = csv.DictReader(stream)
        need(reader.fieldnames == ['arxiv_id', *COUNTERS, 'seconds'], 'unsupported_coverage_header')
        for row in reader:
            paper = row['arxiv_id']
            need(paper in expected_ids and paper not in result, 'coverage_duplicate_or_out_of_range')
            values = {}
            for k in COUNTERS:
                v = row[k]
                need(isinstance(v, str) and re.fullmatch(r'\d+', v) is not None, 'invalid_coverage_count')
                values[k] = int(v)
            try: values['seconds'] = number(float(row['seconds']))
            except (TypeError, ValueError) as exc: raise ReportError('invalid_coverage_seconds') from exc
            # Modern production path: missing is separate; gather_failed overlaps failed.
            partition = sum(values[k] for k in ('versions_parsed', 'versions_empty', 'versions_partial', 'versions_pending', 'versions_failed', 'missing'))
            need(partition == values['versions_total'], 'version_accounting_mismatch')
            need(values['gather_failed'] <= values['versions_failed'], 'gather_failed_scope_mismatch')
            need(values['versions_pending'] == 0, 'nonterminal_parser_versions')
            need(values['elements_after'] <= values['elements_before'], 'element_dedup_mismatch')
            need(values['bibtex_after'] <= values['bibtex_before'], 'bibtex_accounting_mismatch')
            result[paper] = values
    need(result, 'empty_coverage')
    missing = sorted(expected_ids - result.keys())
    need(not missing or approved_partial, 'unapproved_partial_paper_scope')
    return result, missing


def privacy_json(obj):
    """Inspect keys/string values, preserving exact finite numeric metrics."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            need(isinstance(key, str), 'invalid_public_key')
            privacy(key)
            if key.lower() in ('api_key','access_token','authorization'): need(False,'private_content_in_public_output')
            privacy_json(value)
    elif isinstance(obj, list):
        for value in obj: privacy_json(value)
    elif isinstance(obj, str): privacy(obj)
    elif type(obj) in (int, float): number(obj)
    else: need(obj is None or type(obj) is bool, 'invalid_public_scalar')


def privacy_file(path):
    path = Path(path)
    if path.suffix == '.json': privacy_json(strict_load(path, max_bytes=10_000_000))
    else: privacy(path.read_text(encoding='utf8'))
