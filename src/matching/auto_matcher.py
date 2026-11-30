"""Heuristic matching with resumable, bounded publication batches."""

from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata
import socket
import uuid
from contextlib import contextmanager

from standardization.reference_links import normalize_doi_literal
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .candidate_pool import (
    build_candidate_pool,
    pool_fingerprint,
    streaming_pool_fingerprint,
    _read_parquet,
)


# ------------------------------------------------------------------------
# Auto matcher
# ------------------------------------------------------------------------


POLICY = {
    'name': 'doi_or_title_surname_v2',
    'title_threshold': 0.85,
    'title_ratio': 'SequenceMatcher_autojunk_false_on_sorted_normalized_tokens',
    'doi_comparison': 'casefold_after_literal_validation',
    'ambiguity': 'needs_review',
    'doi_mismatch_review': 'only_without_match_and_with_title_surname_evidence',
}
AUTO_LABEL_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('citation_key', pa.string(), nullable=False),
    pa.field('groundtruth_arxiv_id', pa.string()),
    pa.field('label_status', pa.string(), nullable=False),
    pa.field('reason', pa.string(), nullable=False),
    pa.field('qualifying_candidates', pa.list_(pa.string()), nullable=False),
    pa.field('review_candidates', pa.list_(pa.string()), nullable=False),
])
EVIDENCE_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('citation_key', pa.string(), nullable=False),
    pa.field('ref_arxiv_id', pa.string(), nullable=False),
    pa.field('bib_doi_raw', pa.string()),
    pa.field('bib_doi', pa.string()),
    pa.field('ref_doi_raw_values', pa.list_(pa.string()), nullable=False),
    pa.field('ref_doi_values', pa.list_(pa.string()), nullable=False),
    pa.field('ref_doi_sources', pa.list_(pa.string()), nullable=False),
    pa.field('title_similarity', pa.float64(), nullable=False),
    pa.field('shared_surnames', pa.list_(pa.string()), nullable=False),
    pa.field('outcome', pa.string(), nullable=False),
])


def normalize_text(value):
    """Chuẩn hóa Unicode, dấu, chữ hoa và dấu câu cho title/tên."""
    text = unicodedata.normalize('NFKD', value or '').casefold()
    text = ''.join(char for char in text if not unicodedata.combining(char))
    return ' '.join(re.findall(r'[^\W_]+', text, flags=re.UNICODE))


@lru_cache(maxsize=8192)
def _sorted_title(value):
    return ' '.join(sorted(normalize_text(value).split()))


def title_token_sort_ratio(left, right):
    """Tỷ lệ [0, 1], so hai chuỗi token đã sắp xếp; trường thiếu trả 0."""
    left = _sorted_title(left)
    right = _sorted_title(right)
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def author_surnames(authors):
    """Họ trước dấu phẩy hoặc token cuối; bỏ hậu tố và tên chỉ có initial."""
    names = set()
    for author in authors or []:
        surname_part = author.split(',', 1)[0]
        tokens = normalize_text(surname_part).split()
        if tokens and tokens[-1] in {'jr', 'sr', 'ii', 'iii', 'iv'}:
            tokens.pop()
        if tokens and len(tokens[-1]) > 1:
            names.add(tokens[-1])
    return names


def _doi(value):
    if value is None or not value.strip():
        return None, False
    literal = re.sub(r'^doi:\s*', '', value.strip(), flags=re.I)
    normalized = normalize_doi_literal(literal)
    return (normalized.casefold(), False) if normalized else (None, True)


def _paper_dois(papers):
    if papers is None:
        return {}, 'Không cung cấp bảng papers; DOI chỉ lấy từ ref_doi nếu có.'
    if not isinstance(papers, pa.Table):
        papers = _read_parquet(papers)
    if 'arxiv_id' not in papers.column_names:
        raise ValueError('Bảng papers thiếu cột arxiv_id')
    if 'doi' not in papers.column_names:
        return {}, 'Bảng papers thiếu cột doi; chưa bổ sung được DOI từ corpus.'
    indexed = defaultdict(set)
    for row in papers.select(['arxiv_id', 'doi']).to_pylist():
        identifier, doi = row['arxiv_id'], row['doi']
        if not isinstance(identifier, str) or not identifier or identifier != identifier.strip():
            raise ValueError('arxiv_id trong papers phải là chuỗi không rỗng, không có khoảng trắng đầu/cuối')
        if doi is not None and not isinstance(doi, str):
            raise ValueError('doi trong papers phải là chuỗi hoặc null')
        if doi and doi.strip():
            indexed[identifier].add(doi)
    return dict(indexed), None


def _reference_doi(reference, paper_dois):
    """Union bằng chứng trực tiếp và papers; giữ mâu thuẫn để review."""
    sources = []
    raw_values = set()
    direct = reference['ref_doi']
    if direct and direct.strip():
        sources.append('references.ref_doi')
        raw_values.add(direct)
    supplemental = paper_dois.get(reference['ref_arxiv_id'], set())
    if supplemental:
        sources.append('papers.doi')
        raw_values.update(supplemental)
    values = set()
    invalid = False
    for raw in raw_values:
        normalized, malformed = _doi(raw)
        invalid = invalid or malformed
        if normalized:
            values.add(normalized)
    return sorted(raw_values), sorted(values), sources, invalid


@dataclass(frozen=True)
class HeuristicDecision:
    label: dict
    evidence: tuple[dict, ...]


def _iter_decisions(pool, paper_dois, publications, excluded_publications):
    entries = pool.entries.to_pylist()
    available = {entry['arxiv_id'] for entry in entries}
    selected = available if publications is None else set(publications)
    excluded = set(excluded_publications)
    if selected - available or excluded - available:
        raise ValueError('Danh sách publication có ID không xuất hiện trong BibTeX')
    selected = selected - excluded
    references = defaultdict(list)
    for reference in pool.references.to_pylist():
        references[reference['arxiv_id']].append((
            reference, _reference_doi(reference, paper_dois),
            author_surnames(reference['ref_authors'])))
    for entry in entries:
        publication = entry['arxiv_id']
        if publication not in selected:
            continue
        bib_doi, invalid_bib_doi = _doi(entry['doi'])
        surnames = author_surnames(entry['authors'])
        qualifying, review, evidence = [], [], []
        for reference, doi_info, reference_surnames in references[publication]:
            raw_values, ref_dois, sources, invalid_ref_doi = doi_info
            ref_id = reference['ref_arxiv_id']
            similarity = title_token_sort_ratio(entry['title'], reference['ref_title'])
            shared = sorted(surnames & reference_surnames)
            if invalid_bib_doi or invalid_ref_doi:
                outcome = 'invalid_doi'
                review.append(ref_id)
            elif len(ref_dois) > 1:
                outcome = 'reference_doi_conflict'
                review.append(ref_id)
            elif bib_doi and ref_dois:
                if bib_doi == ref_dois[0]:
                    outcome = 'doi_match'
                    qualifying.append(ref_id)
                else:
                    outcome = 'doi_mismatch'
            elif similarity >= POLICY['title_threshold'] and shared:
                outcome = 'title_author_match'
                qualifying.append(ref_id)
            else:
                outcome = 'below_threshold_or_no_shared_surname'
            evidence.append({
                'arxiv_id': publication, 'citation_key': entry['citation_key'],
                'ref_arxiv_id': ref_id, 'bib_doi_raw': entry['doi'], 'bib_doi': bib_doi,
                'ref_doi_raw_values': raw_values, 'ref_doi_values': ref_dois,
                'ref_doi_sources': sources, 'title_similarity': similarity,
                'shared_surnames': shared, 'outcome': outcome,
            })
        # DOI khác chỉ loại cặp đó. Khi chưa có match, chỉ review cặp
        # có title + họ tác giả đạt ngưỡng, không review vì một cặp bất kỳ khác DOI.
        plausible_doi_mismatches = [
            item['ref_arxiv_id'] for item in evidence
            if item['outcome'] == 'doi_mismatch'
            and item['title_similarity'] >= POLICY['title_threshold']
            and item['shared_surnames']
        ]
        # Một ca DOI không xác định vẫn có thể cạnh tranh với match đã tìm thấy.
        if len(qualifying) > 1 or review:
            status, reason, target = 'needs_review', 'ambiguous_candidates_or_doi_evidence', None
        elif len(qualifying) == 1:
            status, reason, target = 'matched', 'unique_rule_match', qualifying[0]
        elif plausible_doi_mismatches:
            status, reason, target = 'needs_review', 'doi_mismatch_with_strong_title_author', None
            review = plausible_doi_mismatches
        else:
            status, reason, target = 'no_match', 'no_qualifying_candidate', None
        if not evidence:
            reason = 'no_candidates'
        label = dict(arxiv_id=publication, citation_key=entry['citation_key'],
            groundtruth_arxiv_id=target, label_status=status, reason=reason,
            qualifying_candidates=qualifying, review_candidates=review)
        yield HeuristicDecision(label, tuple(evidence))


def iter_heuristic_labels(pool, *, papers=None, publications=None, excluded_publications=()):
    """Trả từng quyết định entry cùng bằng chứng cặp; chưa gán partition."""
    paper_dois, _ = _paper_dois(papers)
    yield from _iter_decisions(pool, paper_dois, publications, excluded_publications)


def write_auto_labels(pool, output, *, papers=None, publications=None, excluded_publications=()):
    """Ghi nhãn/audit vào thư mục mới; chỉ tạo _SUCCESS sau khi ghi xong."""
    paper_dois, warning = _paper_dois(papers)
    publications = None if publications is None else sorted(set(publications))
    excluded_publications = sorted(set(excluded_publications))
    decisions = _iter_decisions(pool, paper_dois, publications, excluded_publications)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    publication_counts = defaultdict(Counter)
    label_batch, evidence_batch = [], []
    with (pq.ParquetWriter(output / 'auto_labels.parquet', AUTO_LABEL_SCHEMA) as labels,
          pq.ParquetWriter(output / 'pair_evidence.parquet', EVIDENCE_SCHEMA) as evidence):
        for decision in decisions:
            label_batch.append(decision.label)
            if len(label_batch) >= 1024:
                labels.write_table(pa.Table.from_pylist(label_batch, schema=AUTO_LABEL_SCHEMA))
                label_batch.clear()
            for row in decision.evidence:
                evidence_batch.append(row)
                if len(evidence_batch) >= 8192:
                    evidence.write_table(pa.Table.from_pylist(evidence_batch, schema=EVIDENCE_SCHEMA))
                    evidence_batch.clear()
            counts[decision.label['label_status']] += 1
            publication_counts[decision.label['arxiv_id']][decision.label['label_status']] += 1
        if label_batch:
            labels.write_table(pa.Table.from_pylist(label_batch, schema=AUTO_LABEL_SCHEMA))
        if evidence_batch:
            evidence.write_table(pa.Table.from_pylist(evidence_batch, schema=EVIDENCE_SCHEMA))
    doi_records = {key: sorted(values) for key, values in sorted(paper_dois.items())}
    doi_hash = hashlib.sha256(json.dumps(doi_records, sort_keys=True).encode('utf-8')).hexdigest()
    report = {
        'policy': POLICY, 'candidate_pool_sha256': pool_fingerprint(pool),
        'papers_doi_sha256': doi_hash, 'publications': publications,
        'excluded_publications': excluded_publications, 'counts': dict(counts),
        'completed_publications': sorted(pub for pub, counts in publication_counts.items()
                                         if not counts['needs_review']),
        'review_publications': sorted(pub for pub, counts in publication_counts.items()
                                      if counts['needs_review']),
        'warnings': [warning] if warning else [],
    }
    with pq.ParquetWriter(output / 'review_queue.parquet', AUTO_LABEL_SCHEMA) as writer:
        for batch in pq.ParquetFile(output / 'auto_labels.parquet').iter_batches(batch_size=8192):
            table = pa.Table.from_batches([batch])
            writer.write_table(table.filter(pc.equal(table['label_status'], 'needs_review')))
    report['output_checksums'] = {name: _sha(output / name) for name in (
        'auto_labels.parquet', 'pair_evidence.parquet', 'review_queue.parquet')}
    (output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                                       encoding='utf-8')
    (output / '_SUCCESS').touch()
    return report


def _auto_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bibtex', type=Path, required=True)
    parser.add_argument('--references', type=Path, required=True)
    parser.add_argument('--papers', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--publication', action='append')
    parser.add_argument('--exclude-publication', action='append', default=[])
    parser.add_argument('--batch-publications', type=int, default=0,
                        help='Positive batch size enables resumable, bounded group runs')
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    if args.batch_publications:
        report = run_batched_auto(args.bibtex, args.references, args.out,
            papers=args.papers, publications=args.publication,
            excluded_publications=args.exclude_publication,
            batch_publications=args.batch_publications, workers=args.workers,
            resume=args.resume, log=lambda s: print(s, flush=True))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    pool = build_candidate_pool(args.bibtex, args.references)
    report = write_auto_labels(pool, args.out, papers=args.papers,
        publications=args.publication, excluded_publications=args.exclude_publication)
    print(json.dumps(report, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------------
# Auto batches
# ------------------------------------------------------------------------


_INPUTS = None


def _sha(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _implementation_paths():
    source = Path(__file__).resolve().parent.parent
    paths = {f'matching/{name}': source / 'matching' / name
             for name in ('auto_matcher.py', 'candidate_pool.py')}
    # DOI normalization imports helpers from standardization. Pin its source
    # package conservatively so transitive helper edits also invalidate resume.
    paths.update({f'standardization/{p.name}': p for p in (source / 'standardization').glob('*.py')})
    return paths


def _implementation_checksums():
    return {name: _sha(path) for name, path in sorted(_implementation_paths().items())}


def verify_implementation(config, *, archive_root=None, allow_legacy=False):
    """Schema 3 binds dependency sources; legacy archives are read-only checks."""
    version = config.get('schema_version', 1)
    if type(version) is not int or version not in (1, 2, 3):
        raise ValueError('Unsupported run receipt schema version')
    if version < 3:
        if not allow_legacy or archive_root is None:
            raise ValueError('Legacy run lacks dependency receipts; use a new output for schema 3')
        matcher = Path(archive_root) / 'auto_matcher.py'
        if _sha(matcher) != config.get('matcher_implementation_sha256'):
            raise ValueError('Legacy archived matcher checksum mismatch')
        return 'legacy_matcher_only'
    expected = config.get('implementation_checksums')
    required = {'matching/auto_matcher.py', 'matching/candidate_pool.py',
                'standardization/reference_links.py'}
    if not isinstance(expected, dict) or required - expected.keys():
        raise ValueError('Missing matcher dependency implementation checksums')
    if expected['matching/auto_matcher.py'] != config.get('matcher_implementation_sha256'):
        raise ValueError('Matcher implementation receipts disagree')
    if archive_root is None:
        if expected != _implementation_checksums():
            raise ImplementationDriftError('Matcher dependency implementation changed')
    else:
        root = Path(archive_root).resolve()
        for name, digest in expected.items():
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file() or _sha(path) != digest:
                raise ValueError(f'Archived matcher dependency checksum mismatch: {name}')
    return 'dependency_sources_v1'


def verify_auto_output(directory):
    """Verify the published payload before consuming any labels (including old runs)."""
    directory = Path(directory)
    if (directory / 'invalidated.json').exists():
        raise ValueError('Auto run invalidated by input drift')
    if not (directory / '_SUCCESS').is_file():
        raise ValueError(f'Auto output chưa hoàn tất: {directory}')
    report = json.loads((directory / 'summary.json').read_text(encoding='utf-8'))
    checksums = report.get('output_checksums', {})
    required = {'auto_labels.parquet', 'pair_evidence.parquet', 'review_queue.parquet'}
    if set(checksums) != required:
        raise ValueError('Missing auto output checksums; migrate legacy output explicitly before use')
    if any(not (directory / name).is_file() or _sha(directory / name) != digest
           for name, digest in checksums.items()):
        raise ValueError('Auto output checksum mismatch')
    return report


@contextmanager
def _run_lock(output):
    """One owner for the entire run; a crash leaves a lock for explicit recovery."""
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    path = output.with_name(output.name + '.writer.lock')
    token = uuid.uuid4().hex
    owner = dict(session=token, pid=os.getpid(), hostname=socket.gethostname())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise RuntimeError(f'Auto writer lock exists: {path}; do not remove while a writer is active') from exc
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(owner, handle)
            handle.flush()
            os.fsync(handle.fileno())
        yield token
    finally:
        if path.is_file() and json.loads(path.read_text(encoding='utf-8')).get('session') == token:
            path.unlink()


def _json_write(path, data):
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


class InputDriftError(ValueError):
    """A pinned input changed; this output must never resume."""


class ImplementationDriftError(InputDriftError):
    """Pinned matcher/dependency source changed during the run."""


def _verified_table(path, expected):
    # Hash exactly the buffer passed to the Parquet reader, not a second read
    # of a mutable path. Even an A->B->A replacement cannot label B under A.
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise InputDriftError(f'Input snapshot checksum mismatch: {path}')
    return pq.ParquetFile(pa.BufferReader(data)).read()


def _input_state_matches(output, config):
    hashes = dict(config['input_checksums'])
    hashes.update({str(Path(output) / name): value
                   for name, value in config.get('input_snapshots', {}).items()})
    return all(Path(path).is_file() and _sha(path) == digest for path, digest in hashes.items())


def _initialize(bibtex, references, papers, checksums, implementation=None):
    global _INPUTS
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    try:
        if implementation is not None:
            verify_implementation(implementation)
        _INPUTS = (_verified_table(bibtex, checksums[bibtex]),
                   _verified_table(references, checksums[references]),
                   _verified_table(papers, checksums[papers]) if papers else None)
    except InputDriftError as exc:
        # Initializer errors arrive at the parent as BrokenProcessPool. Preserve
        # drift evidence before losing the original exception type, even if the
        # operator restores the snapshot before the parent checks it again.
        marker = Path(bibtex).parent.parent / 'invalidated.json'
        try:
            with marker.open('x', encoding='utf-8') as handle:
                json.dump(dict(reason='worker_implementation_drift' if isinstance(exc, ImplementationDriftError)
                               else 'worker_input_snapshot_drift', pid=os.getpid(), detail=str(exc)), handle)
        except FileExistsError:
            pass
        raise


def _batch(job):
    target, publications, session, run_fingerprint = job
    target = Path(target)
    ids = pa.array(publications, type=pa.string())
    bib, refs, papers = _INPUTS
    pool = build_candidate_pool(
        bib.filter(pc.is_in(bib['arxiv_id'], value_set=ids)),
        refs.filter(pc.is_in(refs['arxiv_id'], value_set=ids)))
    # Never delete another session's interrupted work or a finished batch.
    temp = target.with_name(target.name + '.working-' + session)
    report = write_auto_labels(pool, temp, papers=papers)
    receipt = dict(schema_version=3, run_fingerprint=run_fingerprint, publications=publications,
        counts=report['counts'], checksums={name: _sha(temp / name) for name in (
            'auto_labels.parquet', 'pair_evidence.parquet', 'summary.json')})
    _json_write(temp / 'batch_receipt.json', receipt)
    temp.rename(target)
    return receipt


def _batch_valid(path, publications, run_fingerprint):
    if not (path / '_SUCCESS').is_file() or not (path / 'batch_receipt.json').is_file():
        return False
    try:
        receipt = json.loads((path / 'batch_receipt.json').read_text(encoding='utf-8'))
        if not isinstance(receipt, dict):
            return False
        checksums = receipt.get('checksums', {})
        if (receipt.get('schema_version') != 3 or receipt.get('run_fingerprint') != run_fingerprint
                or receipt.get('publications') != publications
                or set(checksums) != {'auto_labels.parquet', 'pair_evidence.parquet', 'summary.json'}):
            return False
        if not all((path / name).is_file() and _sha(path / name) == digest
                   for name, digest in checksums.items()):
            return False
        verify_auto_output(path)  # Includes review_queue via the pinned summary.
        return True
    except (OSError, ValueError, TypeError):
        return False


def run_batched_auto(bibtex, references, output, *, papers=None, publications=None,
                     excluded_publications=(), batch_publications=100, workers=1,
                     resume=False, log=print):
    with _run_lock(output) as session:
        try:
            return _run_batched_auto(bibtex, references, output, papers=papers,
                publications=publications, excluded_publications=excluded_publications,
                batch_publications=batch_publications, workers=workers, resume=resume,
                log=log, session=session)
        except BaseException as exc:
            path = Path(output)
            if (path / 'run_config.json').is_file():
                pinned = _read_config(path)
                if isinstance(exc, InputDriftError) or not _input_state_matches(path, pinned):
                    _json_write(path / 'invalidated.json', dict(
                        reason='pinned_implementation_drift' if isinstance(exc, ImplementationDriftError)
                        else 'pinned_input_drift', session=session,
                        detail=str(exc), action='Preserve this output; start a new output directory.'))
            raise


def _run_batched_auto(bibtex, references, output, *, papers=None, publications=None,
                      excluded_publications=(), batch_publications=100, workers=1,
                      resume=False, log=print, session):
    if batch_publications < 1 or workers < 1:
        raise ValueError('Batch size and workers must be positive')
    bibtex, references = Path(bibtex), Path(references)
    output = Path(output)
    if (output / 'invalidated.json').exists():
        raise ValueError('Run invalidated by input drift; preserve evidence and use a new output')
    input_paths = [bibtex, references] + ([Path(papers)] if papers else [])
    if any(p.resolve().is_relative_to(output.resolve()) for p in input_paths):
        raise ValueError('Output cannot contain input files')
    input_hashes = {str(p.resolve()): _sha(p) for p in input_paths}
    implementation = _implementation_checksums()
    config = dict(schema_version=3, input_checksums=input_hashes,
        input_snapshots={f'_inputs/{i}.parquet': input_hashes[str(p.resolve())]
                         for i, p in enumerate(input_paths)},
        matcher_implementation_sha256=implementation['matching/auto_matcher.py'],
        implementation_checksums=implementation,
        policy=POLICY, batch_publications=batch_publications,
        publications=sorted(set(publications)) if publications is not None else None,
        excluded_publications=sorted(set(excluded_publications)))
    if output.exists():
        if not resume:
            raise FileExistsError(output)
        if _read_config(output) != config:
            raise ValueError('Resume inputs, policy, implementation or selection changed')
    else:
        output.mkdir(parents=True)
        _json_write(output / 'run_config.json', config)
        (output / '_inputs').mkdir()
        for i, source in enumerate(input_paths):
            target = output / f'_inputs/{i}.parquet'
            # A partial copy is retained on failure; never overwrite a snapshot.
            with source.open('rb') as reader, target.open('xb') as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
            if _sha(target) != input_hashes[str(source.resolve())]:
                raise InputDriftError('Input checksum changed while copying immutable snapshot')
            target.chmod(0o444)
    if not _input_state_matches(output, config):
        raise InputDriftError('Input checksum changed before loading snapshots')
    verify_implementation(config)
    snapshots = [str((output / f'_inputs/{i}.parquet').resolve()) for i in range(len(input_paths))]
    snapshot_checksums = {name: input_hashes[str(source.resolve())]
                          for name, source in zip(snapshots, input_paths)}
    run_fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    if (output / '_SUCCESS').exists():
        return verify_auto_output(output)
    bib = _verified_table(snapshots[0], snapshot_checksums[snapshots[0]])
    refs = _verified_table(snapshots[1], snapshot_checksums[snapshots[1]])
    available = set(bib['arxiv_id'].to_pylist())
    selected = available if publications is None else set(publications)
    excluded = set(excluded_publications)
    if selected - available or excluded - available:
        raise ValueError('Publication not present in BibTeX')
    selected = sorted(selected - excluded)
    if not selected:
        raise ValueError('No publications selected')
    fingerprint = streaming_pool_fingerprint(bib, refs)
    del bib, refs
    parts = output / '_batches'; parts.mkdir(exist_ok=True)
    jobs = [(parts / f'{i//batch_publications:05d}', selected[i:i+batch_publications])
            for i in range(0, len(selected), batch_publications)]
    pending = [(path, ids) for path,ids in jobs if not _batch_valid(path, ids, run_fingerprint)]
    if any(path.exists() for path, _ in pending):
        raise ValueError('Corrupt finished batch; preserve it and investigate before resuming')
    done = len(jobs) - len(pending)
    started = time.monotonic()
    log(f'Batches: {len(jobs)} | already completed: {done} | publications: {len(selected)}')
    with ProcessPoolExecutor(max_workers=workers, initializer=_initialize,
            initargs=(snapshots[0], snapshots[1], snapshots[2] if papers else None, snapshot_checksums, config)) as executor:
        futures = {executor.submit(_batch, (str(path), ids, session, run_fingerprint)): path for path,ids in pending}
        for future in as_completed(futures):
            receipt = future.result()
            done += 1
            progress = dict(completed_batches=done, total_batches=len(jobs),
                elapsed_this_session_seconds=round(time.monotonic()-started, 1),
                last_batch=futures[future].name, last_batch_counts=receipt['counts'])
            _json_write(output / 'progress.json', progress)
            log(json.dumps(progress, ensure_ascii=False))
    log('All batches completed; merging outputs.')
    counts = Counter(); completed = []; needs_review = []; warnings = set(); doi_hashes = set()
    for path, _ in jobs:
        report = json.loads((path / 'summary.json').read_text(encoding='utf-8'))
        counts.update(report['counts'])
        completed.extend(report['completed_publications'])
        needs_review.extend(report['review_publications'])
        warnings.update(report['warnings']); doi_hashes.add(report['papers_doi_sha256'])
    if len(doi_hashes) != 1:
        raise ValueError('DOI inputs differ between batches')
    for name, schema in [('auto_labels', AUTO_LABEL_SCHEMA), ('pair_evidence', EVIDENCE_SCHEMA)]:
        temp = output / f'{name}.parquet.tmp'
        with pq.ParquetWriter(temp, schema, compression='snappy') as writer:
            for path, _ in jobs:
                for batch in pq.ParquetFile(path / f'{name}.parquet').iter_batches(batch_size=8192):
                    writer.write_batch(batch)
        os.replace(temp, output / f'{name}.parquet')
    with pq.ParquetWriter(output / 'review_queue.parquet', AUTO_LABEL_SCHEMA) as writer:
        for batch in pq.ParquetFile(output / 'auto_labels.parquet').iter_batches(batch_size=8192):
            table = pa.Table.from_batches([batch])
            writer.write_table(table.filter(pc.equal(table['label_status'], 'needs_review')))
    report = dict(policy=POLICY, candidate_pool_sha256=fingerprint,
        papers_doi_sha256=next(iter(doi_hashes)), publications=selected,
        excluded_publications=sorted(excluded), counts=dict(counts),
        completed_publications=sorted(completed), review_publications=sorted(needs_review),
        warnings=sorted(warnings), batch_publications=batch_publications,
        output_checksums={name: _sha(output / name) for name in (
            'auto_labels.parquet', 'pair_evidence.parquet', 'review_queue.parquet')})
    _json_write(output / 'summary.json', report)
    verify_implementation(config)
    if (output / 'invalidated.json').exists() or not _input_state_matches(output, config):
        raise InputDriftError('Input checksum changed during auto run; no _SUCCESS published')
    (output / '_SUCCESS').write_text('completed\n', encoding='utf-8')
    return report


def _read_config(output):
    path = output / 'run_config.json'
    if not path.is_file():
        raise ValueError('Missing original run configuration')
    return json.loads(path.read_text(encoding='utf-8'))


def main():
    import sys
    return _auto_cli()


if __name__ == '__main__':
    main()
