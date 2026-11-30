"""Manual labeling: saved progress, sample plans, table UI and shared notebook form."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import quote, urlsplit
import argparse
import hashlib
import json
import os
import re
import tempfile
import unicodedata

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .auto_matcher import AUTO_LABEL_SCHEMA, normalize_text, _paper_dois, _reference_doi
from .candidate_pool import build_candidate_pool, pool_fingerprint


# ------------------------------------------------------------------------
# Labeling
# ------------------------------------------------------------------------


LABEL_SCHEMA = pa.schema([
    pa.field('arxiv_id', pa.string(), nullable=False),
    pa.field('citation_key', pa.string(), nullable=False),
    pa.field('groundtruth_arxiv_id', pa.string()),
    pa.field('label_status', pa.string(), nullable=False),
    pa.field('reviewer', pa.string(), nullable=False),
    pa.field('updated_at', pa.string(), nullable=False),
])


@contextmanager
def _exclusive_progress(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + '.lock')
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError(f'Labeling progress is already locked: {lock}') from None
    os.close(descriptor)
    try:
        yield
    finally:
        lock.unlink()


def _load_labels(path, fingerprint, entries, references):
    if not path.exists():
        return {}
    table = pq.ParquetFile(path).read()
    metadata = table.schema.metadata or {}
    if metadata.get(b'candidate_pool_sha256') != fingerprint.encode('ascii'):
        raise ValueError('Candidate snapshot changed; use a new progress path or review labels explicitly')
    if not table.schema.remove_metadata().equals(LABEL_SCHEMA):
        raise ValueError('Unexpected manual label schema')
    labels = {}
    for row in table.to_pylist():
        key = (row['arxiv_id'], row['citation_key'])
        target = row['groundtruth_arxiv_id']
        if key not in entries or key in labels:
            raise ValueError(f'Invalid or duplicate label identity: {key}')
        valid_match = row['label_status'] == 'matched' and target in references.get(key[0], set())
        valid_none = row['label_status'] == 'no_match' and target is None
        if not (valid_match or valid_none) or not row['reviewer']:
            raise ValueError(f'Invalid label decision: {key}')
        labels[key] = row
    return labels


def _save_labels(path, labels, fingerprint):
    table = pa.Table.from_pylist([labels[key] for key in sorted(labels)], schema=LABEL_SCHEMA)
    table = table.replace_schema_metadata({b'candidate_pool_sha256': fingerprint.encode('ascii')})
    descriptor, filename = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    os.close(descriptor)
    temporary = Path(filename)
    try:
        pq.write_table(table, temporary)
        with temporary.open('r+b') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _show_record(row, *, reference, output):
    prefix = 'ref_' if reference else ''
    authors = row.get(prefix + 'authors')
    date = row.get('ref_submission_date') if reference else None
    year = (date[:4] if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit()
            else None) if reference else row.get('year')
    output('Tiêu đề — ' + (row.get(prefix + 'title') or '[thiếu dữ liệu]'))
    output('Tác giả — ' + ('; '.join(authors) if authors else '[thiếu dữ liệu]'))
    output('Năm — ' + (str(year) if year is not None else '[thiếu dữ liệu]'))
    output('DOI — ' + (row.get('ref_doi' if reference else 'doi') or '[thiếu dữ liệu]'))
    if reference:
        output('arXiv — https://arxiv.org/abs/' + row['ref_arxiv_id'])
        output('Ngày phía reference — ' + (date or '[thiếu dữ liệu]'))
    else:
        output('Tạp chí — ' + (row.get('journal') or '[thiếu dữ liệu]'))
        output('URL — ' + (row.get('url') or '[thiếu dữ liệu]'))


def run_labeling_session(pool, progress, *, reviewer, publications=None, entry_keys=None,
                         input_fn=input, output=print):
    """Run the same numbered-choice UI in a notebook or terminal.

    Saved matched/no_match rows are decisions. Skipped entries have no label.
    A publication filter limits the UI, while progress retains all publications.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError('A reviewer name is required')
    all_entries = {(row['arxiv_id'], row['citation_key']): row
                   for row in pool.entries.to_pylist()}
    candidates = {}
    for row in pool.references.to_pylist():
        candidates.setdefault(row['arxiv_id'], []).append(row)
    candidate_ids = {pub: {row['ref_arxiv_id'] for row in rows}
                     for pub, rows in candidates.items()}
    selected = set(publications) if publications is not None else {key[0] for key in all_entries}
    unknown = selected - {key[0] for key in all_entries}
    if unknown:
        raise ValueError(f'Unknown publications: {sorted(unknown)}')
    keys = [key for key in sorted(all_entries) if key[0] in selected]
    if entry_keys is not None:
        requested = {tuple(key) for key in entry_keys}
        if requested - set(keys):
            raise ValueError('Entry selection contains unknown or excluded entries')
        keys = [key for key in keys if key in requested]
    fingerprint = pool_fingerprint(pool)
    path = Path(progress)
    with _exclusive_progress(path):
        labels = _load_labels(path, fingerprint, all_entries, candidate_ids)
        pending = [index for index, key in enumerate(keys) if key not in labels]
        index = pending[0] if pending else 0
        while index < len(keys):
            key = keys[index]
            rows = candidates.get(key[0], [])
            done = sum(item in labels for item in keys)
            output(f'\nEntry {index + 1}/{len(keys)} | đã gán nhãn {done}/{len(keys)}')
            output(f'Bài báo — {key[0]} | Khóa trích dẫn — {key[1]}')
            _show_record(all_entries[key], reference=False, output=output)
            previous = labels.get(key)
            output('Nhãn đã lưu — ' + (
                str(previous['groundtruth_arxiv_id']) if previous and previous['label_status'] == 'matched'
                else 'không có match' if previous else 'chưa gán nhãn'))
            output(f'Ứng viên — {len(rows)}')
            for number, row in enumerate(rows, start=1):
                output(f'\n[{number}] {row["ref_arxiv_id"]}')
                _show_record(row, reference=True, output=output)
            output('\nNhập số để chọn match | n = không có match | s = bỏ qua | p = quay lại | c = xóa nhãn | q = thoát')
            try:
                command = input_fn('Lựa chọn: ').strip().lower()
            except (EOFError, KeyboardInterrupt):
                break
            if command == 'q':
                break
            if command == 'p':
                index = max(0, index - 1)
                continue
            if command == 's':
                index += 1
                continue
            if command == 'c':
                updated = dict(labels)
                updated.pop(key, None)
                _save_labels(path, updated, fingerprint)
                labels = updated
                continue
            if command == 'n':
                target = None
            elif command.isascii() and command.isdigit() and 1 <= int(command) <= len(rows):
                target = rows[int(command) - 1]['ref_arxiv_id']
            else:
                output('Lựa chọn không hợp lệ. Nhập số ứng viên hoặc một lệnh trong hướng dẫn.')
                continue
            updated = dict(labels)
            updated[key] = {
                'arxiv_id': key[0], 'citation_key': key[1],
                'groundtruth_arxiv_id': target,
                'label_status': 'no_match' if target is None else 'matched',
                'reviewer': reviewer.strip(),
                'updated_at': datetime.now(timezone.utc).isoformat(),
            }
            _save_labels(path, updated, fingerprint)
            labels = updated
            output('Đã lưu nhãn.')
            index += 1
        labeled = sum(key in labels for key in keys)
        output(f'Đã kết thúc phiên. Đã gán nhãn {labeled}/{len(keys)} entry được chọn.')
        return pa.Table.from_pylist([labels[key] for key in sorted(labels)], schema=LABEL_SCHEMA)


def _labeling_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bibtex', required=True, type=Path)
    parser.add_argument('--references', required=True, type=Path)
    parser.add_argument('--progress', required=True, type=Path)
    parser.add_argument('--reviewer', required=True)
    parser.add_argument('--publication', action='append')
    args = parser.parse_args()
    pool = build_candidate_pool(args.bibtex, args.references)
    run_labeling_session(pool, args.progress, reviewer=args.reviewer,
                         publications=args.publication)


# ------------------------------------------------------------------------
# Dataset plan
# ------------------------------------------------------------------------


def _write_plan(path, plan):
    descriptor, temporary_name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(plan, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def personal_manual_plan(pool, path, *, member, reviewer, seed=42, group_members=4,
                         publications=None, excluded_publications=(), checkpoint=None,
                         snapshots=None, progress=None):
    """Persist five personal publications without needing the other members' data.

    Existing plans are never resampled; legacy progress requires its original
    plan. Optional quality artifacts restrict selection but do not certify the
    snapshot or make local quotas equivalent to group acceptance.
    """
    if not member or not reviewer or type(seed) is not int:
        raise ValueError('Cần mã thành viên, người gán nhãn và seed nguyên')
    if type(group_members) is not int or group_members < 1:
        raise ValueError('Số thành viên nhóm phải là số nguyên dương')
    if publications is not None and (len(publications) != 5 or len(set(publications)) != 5):
        raise ValueError('MANUAL_PUBLICATIONS phải gồm đúng 5 ID khác nhau')
    requested = None if publications is None else sorted(set(publications))
    excluded = sorted(set(excluded_publications))
    selection = dict(seed=seed, publications=requested, excluded_publications=excluded)
    fingerprint = pool_fingerprint(pool)
    path = Path(path)
    with _exclusive_progress(path):
        if path.exists():
            plan = json.loads(path.read_text(encoding='utf-8'))
            if plan.get('candidate_pool_sha256') != fingerprint:
                raise ValueError('Kế hoạch cá nhân thuộc snapshot khác; không ghi đè kế hoạch/nhãn cũ')
            if plan.get('member') != member or plan.get('selection_request') != selection:
                raise ValueError('Cấu hình chọn bài khác kế hoạch đã lưu; dùng lại cấu hình cũ')
            assignments = plan.get('manual_assignments', [])
            known = {(r['arxiv_id'], r['citation_key']) for r in pool.entries.to_pylist()}
            if (plan.get('scope') != 'personal_manual_only' or len(assignments) != 5 or
                len({a['arxiv_id'] for a in assignments}) != 5 or
                any(a.get('owner') != member or len(a.get('citation_keys', [])) < 20 or
                    len(set(a['citation_keys'])) != len(a['citation_keys']) or
                    any((a['arxiv_id'], k) not in known for k in a['citation_keys'])
                    for a in assignments)):
                raise ValueError('Kế hoạch cá nhân đã lưu không đúng phân công 5 bài × ít nhất 20 entry')
            return plan
        if progress is not None and Path(progress).exists():
            raise ValueError('Đã có nhãn cũ nhưng chưa có kế hoạch cá nhân. Chọn PLAN_MODE=existing '
                             'và điền PLAN_PATH gốc để tiếp tục; không chọn lại 5 bài')
        summary = {r['arxiv_id']: r for r in pool.summary.to_pylist()}
        if requested is not None and (len(requested) != 5 or set(requested) - set(summary)):
            raise ValueError('MANUAL_PUBLICATIONS phải gồm đúng 5 ID khác nhau có trong BibTeX')
        rows_by_pub = defaultdict(list)
        if snapshots is not None:
            for row in snapshots.to_pylist():
                if row.get('scope') == 'version_query':
                    rows_by_pub[row['arxiv_id']].append(row)
        eligible, rejected = [], []
        for pub, item in sorted(summary.items()):
            reasons = []
            if item['bibtex_entries'] < 20:
                reasons.append('fewer_than_20_entries')
            if not item['candidate_references']:
                reasons.append('no_arxiv_candidates')
            if pub in excluded:
                reasons.append('explicitly_excluded')
            stats = None
            if checkpoint is not None:
                stats = checkpoint.get('processed', {}).get(pub, {}).get('stats')
                if not stats:
                    reasons.append('missing_checkpoint_publication')
                else:
                    if stats.get('bibtex_after') != item['bibtex_entries']:
                        raise ValueError(f'BibTeX khác số dòng checkpoint: {pub}')
                    if any(stats.get(k, 0) for k in ('versions_failed', 'versions_partial',
                           'versions_pending', 'missing', 'bibtex_conflicts', 'bibtex_unresolved',
                           'bibtex_unexportable')):
                        reasons.append('incomplete_or_conflicting_m2')
                    total = stats.get('versions_total', 0)
                    if (total < 1 or stats.get('versions_parsed', 0) < 1 or
                        stats.get('versions_parsed', 0) + stats.get('versions_empty', 0) != total):
                        reasons.append('unaccounted_or_unparsed_versions')
            if snapshots is not None:
                snapshots_for_pub = rows_by_pub[pub]
                versions = [r['version'] for r in snapshots_for_pub]
                if (not versions or len(versions) != len(set(versions)) or
                    any(r.get('status') != 'succeeded' or r.get('reference_count') is None
                        for r in snapshots_for_pub) or
                    (stats is not None and set(versions) != set(range(1, stats.get('versions_total', 0) + 1)))):
                    reasons.append('incomplete_reference_snapshots')
            if reasons:
                rejected.append(dict(arxiv_id=pub, reasons=reasons))
            else:
                eligible.append(pub)
        if requested is not None:
            if set(requested) - set(eligible):
                raise ValueError('Bài chọn thủ công không đạt điều kiện: ' + ', '.join(sorted(set(requested) - set(eligible))))
            chosen = requested
        else:
            if len(eligible) < 5:
                raise ValueError(f'Chỉ có {len(eligible)} bài đủ điều kiện, cần 5. Kiểm tra dữ liệu và báo cáo M1/M2')
            chosen = sorted(eligible, key=lambda p: _rank(seed, 'personal:' + member, p))[:5]
        keys = defaultdict(list)
        for row in pool.entries.to_pylist():
            if row['arxiv_id'] in chosen:
                keys[row['arxiv_id']].append(row['citation_key'])
        plan = dict(schema_version=2, scope='personal_manual_only', corpus_complete=False,
            candidate_pool_sha256=fingerprint, seed=seed, member=member, reviewer=reviewer,
            group_members=group_members, selection_request=selection,
            manual_assignments=[dict(arxiv_id=pub, owner=member, label_status='pending',
                citation_keys=sorted(keys[pub], key=lambda k: _rank(seed, f'entry:{pub}', k))[:20],
                bibtex_entries=summary[pub]['bibtex_entries'],
                candidate_references=summary[pub]['candidate_references']) for pub in chosen],
            exclusions=rejected, quality_artifacts=dict(checkpoint=checkpoint is not None,
                reference_snapshots=snapshots is not None),
            warnings=[message for condition, message in [
                (checkpoint is None, 'Chưa kiểm tra chất lượng/độ đầy đủ M2 vì không cung cấp checkpoint'),
                (snapshots is None, 'Chưa xác minh snapshot references; candidate rỗng/thiếu không phải nhãn âm'),
                (checkpoint is None or snapshots is None, 'Lựa chọn tạm dựa trên bảng hiện có; chưa thay nghiệm thu dữ liệu')]
                if condition],
            outstanding=['human_labels', 'group_publication_overlap_check', 'group_quota_and_partition'])
        _write_plan(path, plan)
        return plan


def _rank(seed, scope, value):
    return hashlib.sha256(f'{seed}|{scope}|{value}'.encode('utf-8')).hexdigest(), value


def prepare_dataset_plan(pool, papers, checkpoint, snapshots, *, members=3, seed=42,
                         corpus_complete=False):
    """Select before matching; incomplete inputs stay visible in an exclusion audit.

    This prepares work, not labels or a final train/valid/test split. Empty but
    successful S2 snapshots are valid. Manual work uses nonempty candidate pools.
    Missing optional BibTeX fields are reported without filtering easy examples.
    """
    if type(members) is not int or members < 1 or type(seed) is not int:
        raise ValueError('members must be positive and seed must be an integer')
    universe_list = papers['arxiv_id'].to_pylist()
    universe = set(universe_list)
    if len(universe) != len(universe_list) or any(not x for x in universe):
        raise ValueError('papers must contain unique, nonempty publication IDs')
    processed = checkpoint['processed']
    if set(processed) != universe:
        raise ValueError('M1 papers and M2 checkpoint publication IDs differ')
    summary = {r['arxiv_id']: r for r in pool.summary.to_pylist()}
    if set(summary) - universe or set(pool.references['arxiv_id'].to_pylist()) - universe:
        raise ValueError('Candidate pool contains publications outside papers')
    version_rows = defaultdict(list)
    for row in snapshots.to_pylist():
        if row['arxiv_id'] not in universe:
            raise ValueError('Reference snapshot publication outside papers')
        if row['scope'] == 'version_query':
            version_rows[row['arxiv_id']].append(row)
    eligible, exclusions = [], []
    for pub in sorted(universe):
        reasons = []
        stats = processed[pub]['stats']
        observed = summary.get(pub, {}).get('bibtex_entries', 0)
        if 'bibtex_after' in stats and observed != stats['bibtex_after']:
            raise ValueError(f'M2 BibTeX count differs from checkpoint: {pub}')
        total = stats.get('versions_total', 0)
        if pub not in summary:
            reasons.append('no_exported_bibtex')
        if any(stats.get(k, 0) for k in
               ('versions_failed', 'versions_partial', 'versions_pending', 'missing',
                'bibtex_unresolved', 'bibtex_unexportable', 'bibtex_conflicts')):
            reasons.append('incomplete_or_conflicting_m2')
        if (total < 1 or stats.get('versions_parsed', 0) < 1 or
                stats.get('versions_parsed', 0) + stats.get('versions_empty', 0) != total):
            reasons.append('unaccounted_or_unparsed_versions')
        rows = version_rows[pub]
        versions = [r['version'] for r in rows]
        if (set(versions) != set(range(1, total + 1)) or len(versions) != total or
                any(r['status'] != 'succeeded' or r['reference_count'] is None
                    for r in rows)):
            reasons.append('incomplete_reference_snapshots')
        if reasons:
            exclusions.append(dict(arxiv_id=pub, reasons=reasons))
        else:
            eligible.append(pub)
    manual_candidates = [p for p in eligible if summary[p]['bibtex_entries'] >= 20
                         and summary[p]['candidate_references'] > 0]
    manual_candidates.sort(key=lambda p: _rank(seed, 'manual', p))
    manual_count = members * 5
    if len(manual_candidates) < manual_count:
        raise ValueError('Not enough complete publications for manual assignment')
    manual = manual_candidates[:manual_count]
    auto_candidates = sorted(set(eligible) - set(manual),
                             key=lambda p: _rank(seed, 'auto', p))
    auto_required = max(2 * members, (len(universe) - manual_count + 9) // 10)
    if len(auto_candidates) < auto_required:
        raise ValueError('Not enough complete publications for provisional auto quota')
    entries = pool.entries.to_pylist()
    by_pub = defaultdict(list)
    for row in entries:
        by_pub[row['arxiv_id']].append(row['citation_key'])
    assignments = []
    for i, pub in enumerate(manual):
        keys = sorted(by_pub[pub], key=lambda k: _rank(seed, f'entry:{pub}', k))[:20]
        assignments.append(dict(arxiv_id=pub, owner=f'member{i // 5 + 1}',
            citation_keys=keys, label_status='pending', **{
                k: summary[pub][k] for k in ('bibtex_entries', 'candidate_references')}))
    return dict(
        schema_version=1, candidate_pool_sha256=pool_fingerprint(pool), seed=seed,
        scope='complete_corpus' if corpus_complete else 'provisional_range',
        corpus_complete=corpus_complete, publications=len(universe),
        eligible_publications=len(eligible), manual_assignments=assignments,
        auto_publications=auto_candidates[:auto_required],
        provisional_auto_required=auto_required, exclusions=exclusions,
        exclusion_reason_counts=dict(Counter(reason for r in exclusions for reason in r['reasons'])),
        missing_entry_fields={k: sum(not row[k] for row in entries)
                              for k in ('title', 'authors', 'year', 'doi')},
        selection_policy={
            'ranking': 'SHA256(seed|scope|ID); no heuristic results used for selection',
            'manual': '5 publications/member; 20 sampled entries/publication; nonempty candidates',
            'auto': 'all entries of selected publications, including valid empty candidate pools',
            'eligibility': 'all versions accounted; M2 no failures/conflicts; S2 snapshots successful',
            'reference_scope': 'M1 deduplicated paper union; not a verified per-version bibliography',
        },
        outstanding=['human_manual_labels', 'resolve_auto_needs_review',
                     'merge_remaining_group_ranges_and_recompute_quota', 'final_partition_and_export'],
    )


def _plan_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True,
                        help='Root containing m1 and m2 input subdirectories')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--members', type=int, default=3)
    parser.add_argument('--seed', type=int, default=42)
    args = parser.parse_args()
    root = args.input
    manifest = json.loads((root / 'm1/manifest.json').read_text(encoding='utf-8'))
    checksums = {}
    for name in ('papers.parquet', 'references.parquet', 'reference_snapshots.parquet'):
        with (root / 'm1' / name).open('rb') as handle:
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        if digest != manifest['checksums'][name]:
            raise ValueError(f'M1 checksum mismatch: {name}')
        checksums[name] = digest
    pool = build_candidate_pool(root / 'm2/bibtex.parquet', root / 'm1/references.parquet')
    plan = prepare_dataset_plan(pool, pq.read_table(root / 'm1/papers.parquet'),
        json.loads((root / 'm2/checkpoint.json').read_text(encoding='utf-8')),
        pq.read_table(root / 'm1/reference_snapshots.parquet'), members=args.members, seed=args.seed)
    plan['verified_m1_checksums'] = checksums
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in plan.items()
                      if k not in ('manual_assignments', 'auto_publications', 'exclusions')},
                     ensure_ascii=False, indent=2))


# ------------------------------------------------------------------------
# Labeling table
# ------------------------------------------------------------------------


class TableSession:
    """Annotation state, with short write locks and conflict checks per entry.

    DOI enrichment is presentation only: it never changes pool fingerprints or
    adds/removes/ranks candidates. Legacy CLI labels remain readable unchanged.
    """

    def __init__(self, pool, progress, *, reviewer, publications=None, entry_keys=None,
                 papers=None):
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError('Điền REVIEWER trước khi mở bảng gán nhãn')
        self.reviewer = reviewer.strip()
        self.progress = Path(progress)
        self.fingerprint = pool_fingerprint(pool)
        self.entries = {(r['arxiv_id'], r['citation_key']): r for r in pool.entries.to_pylist()}
        self.candidates = {}
        paper_dois, warning = _paper_dois(papers)
        self.doi_warning = warning.replace('Bảng papers', 'Bảng DOI bổ sung') if warning and papers is not None else None
        self.dois = {}
        for row in pool.references.to_pylist():
            self.candidates.setdefault(row['arxiv_id'], []).append(row)
            raw, values, sources, invalid = _reference_doi(row, paper_dois)
            self.dois[(row['arxiv_id'], row['ref_arxiv_id'])] = {
                'raw': raw, 'values': values, 'sources': sources, 'invalid': invalid}
        self.candidate_ids = {p: {r['ref_arxiv_id'] for r in rows}
                              for p, rows in self.candidates.items()}
        available = {key[0] for key in self.entries}
        selected = available if publications is None else set(publications)
        if selected - available:
            raise ValueError('Phân công chứa publication không có trong BibTeX')
        keys = [k for k in sorted(self.entries) if k[0] in selected]
        if entry_keys is not None:
            requested = {tuple(k) for k in entry_keys}
            if requested - set(keys):
                raise ValueError('Phân công chứa entry không có trong các publication đã chọn')
            keys = [k for k in keys if k in requested]
        if not keys:
            raise ValueError('Không có entry được chọn; kiểm tra MEMBER hoặc review queue')
        self.keys = keys
        self.labels = {}
        self.refresh()
        self.index = next((i for i, key in enumerate(keys) if key not in self.labels), 0)

    @property
    def key(self):
        return self.keys[self.index]

    def refresh(self):
        with _exclusive_progress(self.progress):
            self.labels = _load_labels(self.progress, self.fingerprint,
                                       self.entries, self.candidate_ids)

    def visible_candidates(self, query=''):
        """All search tokens must occur somewhere in the displayed metadata."""
        tokens = normalize_text(query).split()
        rows = self.candidates.get(self.key[0], [])
        if not tokens:
            return list(rows)
        result = []
        for row in rows:
            doi = self.dois[(self.key[0], row['ref_arxiv_id'])]
            haystack = normalize_text(' '.join([
                row['ref_arxiv_id'], row.get('ref_title') or '',
                ' '.join(row.get('ref_authors') or []),
                row.get('ref_submission_date') or '', *doi['raw'], *doi['values']]))
            if all(token in haystack for token in tokens):
                result.append(row)
        return result

    def save(self, target=None, *, clear=False, expected_key=None):
        key = self.key
        if expected_key is not None and key != expected_key:
            raise RuntimeError('Entry đã đổi; hãy chọn ở bảng hiện tại')
        if target is not None and target not in self.candidate_ids.get(key[0], set()):
            raise ValueError('Ứng viên không thuộc publication hiện tại')
        with _exclusive_progress(self.progress):
            current = _load_labels(self.progress, self.fingerprint,
                                   self.entries, self.candidate_ids)
            if current.get(key) != self.labels.get(key):
                raise RuntimeError('Entry đã được sửa ở phiên khác. Bấm Nạp lại tiến độ trước.')
            if clear:
                current.pop(key, None)
            else:
                current[key] = dict(arxiv_id=key[0], citation_key=key[1],
                    groundtruth_arxiv_id=target,
                    label_status='no_match' if target is None else 'matched',
                    reviewer=self.reviewer, updated_at=datetime.now(timezone.utc).isoformat())
            _save_labels(self.progress, current, self.fingerprint)
            self.labels = current

    def next_pending(self):
        for offset in range(1, len(self.keys) + 1):
            index = (self.index + offset) % len(self.keys)
            if self.keys[index] not in self.labels:
                self.index = index
                return True
        return False

    def progress_rows(self):
        totals = Counter(k[0] for k in self.keys)
        done = Counter(k[0] for k in self.keys if k in self.labels)
        return [dict(arxiv_id=p, selected_entries=totals[p], confirmed=done[p],
                     pending=totals[p] - done[p]) for p in sorted(totals)]


def _text(value):
    return escape(str(value)) if value is not None and value != '' else '[thiếu dữ liệu]'


def _link(url, label):
    try:
        allowed = isinstance(url, str) and urlsplit(url).scheme.lower() in ('https', 'http')
    except ValueError:
        allowed = False
    if not allowed:
        return _text(url)
    return (f'<a href="{escape(url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{escape(label)}</a>')


def _authors(values):
    if not values:
        return '[thiếu dữ liệu]'
    if len(values) <= 3:
        return _text('; '.join(values))
    return (f'<details><summary>{_text("; ".join(values[:3]))} '
            f'(+{len(values) - 3})</summary>{_text("; ".join(values))}</details>')


def entry_html(session):
    row = session.entries[session.key]
    old = session.labels.get(session.key)
    label = ('Chưa gán nhãn' if not old else
             'Không có match' if old['label_status'] == 'no_match' else
             'Match → ' + old['groundtruth_arxiv_id'])
    return f'''<section class="m3-entry" style="border:1px solid #a7b4c8;padding:14px;border-radius:8px">
    <b>ENTRY CẦN GÁN NHÃN · {_text(session.key[0])}</b>
    <h3 style="margin:8px 0">{_text(row['title'])}</h3>
    <div><b>Tác giả:</b> {_authors(row['authors'])}</div>
    <div><b>Năm:</b> {_text(row['year'])} · <b>DOI:</b> {_text(row['doi'])}</div>
    <div><b>Tạp chí:</b> {_text(row['journal'])} · <b>URL:</b> {_link(row['url'], 'Mở nguồn')}</div>
    <details><summary>Khóa trích dẫn</summary>{_text(session.key[1])}</details>
    <div style="margin-top:8px"><b>Nhãn đã lưu:</b> {_text(label)}</div></section>'''


def candidate_cells_html(session, row):
    """One compact HTML table row, escaped before display."""
    identifier = row['ref_arxiv_id']
    info = session.dois[(session.key[0], identifier)]
    doi_text = '<br>'.join(_text(v) for v in info['values']) or '[thiếu dữ liệu]'
    if info['invalid'] or len(info['values']) > 1:
        doi_text += '<br><b>DOI cần kiểm tra</b>'
    if info['raw'] and info['raw'] != info['values']:
        doi_text += ('<details><summary>Giá trị gốc</summary>'
                     + '<br>'.join(_text(v) for v in info['raw']) + '</details>')
    if info['sources']:
        names = {'papers.doi': 'Bảng DOI bổ sung', 'references.ref_doi': 'References gốc'}
        doi_text += '<br><small>Nguồn: ' + _text(', '.join(names.get(v, v) for v in info['sources'])) + '</small>'
    date = row.get('ref_submission_date')
    year = date[:4] if isinstance(date, str) and len(date) >= 4 else None
    arxiv = _link('https://arxiv.org/abs/' + quote(identifier, safe='/'), identifier)
    return f'''<table style="width:100%;table-layout:fixed;border-collapse:collapse"><colgroup>
    <col style="width:13%"><col style="width:33%"><col style="width:24%">
    <col style="width:6%"><col style="width:24%"></colgroup><tbody><tr>
    <td>{arxiv}</td><td><b>{_text(row['ref_title'])}</b></td>
    <td>{_authors(row['ref_authors'])}</td><td>{_text(year)}</td><td>{doi_text}</td>
    </tr></tbody></table>'''


def _close_widgets(roots):
    """Dispose complete replaced subtrees, including layout/style comms."""
    seen = set()
    def close(widget):
        if widget is None or id(widget) in seen:
            return
        seen.add(id(widget))
        for child in getattr(widget, 'children', ()):
            close(child)
        close(getattr(widget, 'layout', None))
        close(getattr(widget, 'style', None))
        widget.close()
    for root in roots:
        close(root)


class LabelingTable:
    """ipywidgets UI, with no predicted labels, score ranking or automatic selection."""

    def __init__(self, session, *, page_size=10):
        import ipywidgets as w
        if type(page_size) is not int or page_size < 1:
            raise ValueError('page_size phải là số nguyên dương')
        self.session, self.page_size = session, page_size
        self.page, self.query, self.closed = 0, '', False
        self._token, self._row_widgets = None, []
        self.status = w.HTML()
        self.header = w.HTML()
        self.entry = w.HTML()
        self.search = w.Text(placeholder='Tìm theo từ trong title, tác giả, arXiv ID, DOI…',
                             layout=w.Layout(width='75%'), continuous_update=False)
        self.search.observe(self._search_changed, names='value')
        self.search_reset = w.Button(description='Xem tất cả')
        self.search_reset.on_click(lambda _: self._reset_search())
        self.table = w.VBox(layout=w.Layout(overflow='auto', width='100%'))
        self.paging = w.HBox()
        self.actions = w.HBox(layout=w.Layout(flex_flow='row wrap'))
        self.navigation = w.VBox()
        self.root = w.VBox([w.HTML('''<style>.m3-labeling td {vertical-align:top;padding:9px 7px;
            overflow-wrap:anywhere;border-bottom:1px solid #b9c3ce}
            .m3-labeling a{color:#1565c0}.m3-labeling small{font-size:11px}</style>'''),
            self.header, self.navigation, self.entry,
            w.HBox([self.search, self.search_reset]), self.table, self.paging,
            self.actions, self.status])
        self.root.add_class('m3-labeling')
        self.render()

    def _search_changed(self, change):
        self.query, self.page = change['new'], 0
        self.render()

    def _reset_search(self):
        if self.search.value:
            self.search.value = ''
        else:
            self.query, self.page = '', 0
            self.render()

    def _run(self, action, token):
        if self.closed or token is not self._token:
            return
        try:
            message = action()
            self.render()
            self.status.value = '<b>' + _text(message or 'Đã cập nhật.') + '</b>'
        except Exception as exc:
            self.status.value = '<b>Lỗi:</b> ' + _text(str(exc))

    def _button(self, description, action, *, disabled=False, style=''):
        import ipywidgets as w
        token = self._token
        button = w.Button(description=description, disabled=disabled, button_style=style,
                          layout=w.Layout(width='auto', min_width='75px'))
        button.on_click(lambda _: self._run(action, token))
        self._row_widgets.append(button)
        return button

    def _decide(self, target, key):
        self.session.save(target, expected_key=key)
        pending = self.session.next_pending()
        self.query, self.page = '', 0
        self.search.value = ''
        return ('Đã lưu và chuyển đến entry chưa gán nhãn.' if pending else
                'Đã lưu. Tất cả entry trong phân công đã có nhãn xác nhận.')

    def _move(self, delta):
        self.session.index = max(0, min(len(self.session.keys) - 1, self.session.index + delta))
        self.query, self.page = '', 0
        self.search.value = ''
        return 'Đã chuyển entry; không thay đổi nhãn.'

    def _pending(self):
        self.session.next_pending()
        self.query, self.page = '', 0
        self.search.value = ''
        return 'Đang hiển thị entry chưa gán nhãn, nếu còn.'

    def _clear(self):
        self.session.save(clear=True, expected_key=self.session.key)
        return 'Đã xóa nhãn; entry trở lại trạng thái chưa gán.'

    def _refresh(self):
        self.session.refresh()
        return 'Đã nạp lại nhãn từ file tiến độ.'

    def _choose_entry(self, change):
        if change['new'] is not None:
            self.session.index = self.session.keys.index(change['new'])
            self.query, self.page = '', 0
            self.search.value = ''
            self.render()

    def _choose_publication(self, change):
        pub = change['new']
        keys = [k for k in self.session.keys if k[0] == pub]
        if keys:
            key = next((k for k in keys if k not in self.session.labels), keys[0])
            self._choose_entry({'new': key})

    def render(self):
        import ipywidgets as w
        if self.closed:
            return
        self._token = object()
        # Old controls no longer act on the next entry; dispose their comms.
        _close_widgets([*self.navigation.children, *self.table.children,
                        *self.paging.children, *self.actions.children])
        self._row_widgets = []
        s = self.session
        progress = s.progress_rows()
        done = sum(r['confirmed'] for r in progress)
        self.header.value = ('<h3>Bảng gán nhãn thủ công</h3>'
            f'<b>{_text(s.reviewer)}</b> · Đã xác nhận {done}/{len(s.keys)} entry · '
            f'Đang xem entry {s.index + 1}/{len(s.keys)}<br>'
            + ' | '.join(f'{_text(r["arxiv_id"])}: {r["confirmed"]}/{r["selected_entries"]}'
                         for r in progress)
            + '<br><small>Năm reference lấy từ ngày phía S2, không khẳng định là năm nộp arXiv.</small>')
        if s.doi_warning:
            self.header.value += '<br><b>Lưu ý DOI:</b> ' + _text(s.doi_warning)
        pubs = w.Dropdown(options=[r['arxiv_id'] for r in progress], value=s.key[0],
                           description='Bài báo:', layout=w.Layout(width='320px'))
        options = []
        for key in s.keys:
            if key[0] == s.key[0]:
                row = s.entries[key]
                state = '✓ ' if key in s.labels else '○ '
                options.append((state + (row['title'] or key[1])[:100], key))
        entries = w.Dropdown(options=options, value=s.key, description='Entry:',
                             layout=w.Layout(width='95%'))
        pubs.observe(self._choose_publication, names='value')
        entries.observe(self._choose_entry, names='value')
        self._row_widgets.extend([pubs, entries])
        self.navigation.children = (pubs, entries)
        self.entry.value = entry_html(s)
        rows = s.visible_candidates(self.query)
        total = len(s.candidates.get(s.key[0], []))
        pages = max(1, (len(rows) + self.page_size - 1) // self.page_size)
        self.page = min(self.page, pages - 1)
        title = w.HTML(f'<b>Ứng viên: {len(rows)}/{total}</b> · '
                      'Lọc theo từ khóa do bạn nhập, không theo dự đoán matcher.')
        header = w.HBox([w.HTML('<b>Chọn</b>', layout=w.Layout(width='85px', flex='0 0 85px')),
            w.HTML('''<table style="width:100%;table-layout:fixed"><colgroup>
            <col style="width:13%"><col style="width:33%"><col style="width:24%">
            <col style="width:6%"><col style="width:24%"></colgroup><tr>
            <th>arXiv</th><th>Tiêu đề</th><th>Tác giả</th><th>Năm</th><th>DOI</th>
            </tr></table>''', layout=w.Layout(flex='1 1 auto'))],
            layout=w.Layout(min_width='900px'))
        items = [title, header]
        for row in rows[self.page * self.page_size:(self.page + 1) * self.page_size]:
            target, key = row['ref_arxiv_id'], s.key
            button = self._button('Chọn', lambda t=target, k=key: self._decide(t, k))
            button.layout.width, button.layout.flex = '85px', '0 0 85px'
            content = w.HTML(candidate_cells_html(s, row), layout=w.Layout(flex='1 1 auto'))
            self._row_widgets.append(content)
            items.append(w.HBox([button, content], layout=w.Layout(min_width='900px')))
        if not rows:
            items.append(w.HTML('Không có kết quả lọc. Bấm Xem tất cả trước khi kết luận không có match.'
                                if self.query.strip() else 'Publication này không có reference ứng viên.'))
        self.table.children = tuple(items)
        self.paging.children = (
            self._button('← Trang', lambda: self._page(-1), disabled=self.page == 0),
            w.HTML(f'Trang {self.page + 1}/{pages}'),
            self._button('Trang →', lambda: self._page(1), disabled=self.page + 1 >= pages))
        self.actions.children = (
            self._button('Không có match', lambda k=s.key: self._decide(None, k),
                         disabled=bool(self.query.strip())),
            self._button('Chưa chắc / Tiếp', lambda: self._move(1)),
            self._button('← Entry', lambda: self._move(-1)),
            self._button('Entry chưa gán', self._pending),
            self._button('Xóa nhãn', self._clear, disabled=s.key not in s.labels),
            self._button('Nạp lại tiến độ', self._refresh))
        self._row_widgets.extend([title, header, *[x for x in items[2:] if isinstance(x, w.HBox)]])
        self.status.value = ('Lọc đang bật: Không có match bị khóa. Bấm Xem tất cả để đối chiếu đầy đủ.'
                             if self.query.strip() else
                             'Chọn một dòng sẽ lưu ngay rồi chuyển entry. Chưa chắc / Tiếp không tạo nhãn.')

    def _page(self, delta):
        self.page += delta
        return 'Đã đổi trang ứng viên; không thay đổi nhãn.'

    def close(self):
        self.closed = True
        _close_widgets([self.root])


def show_labeling_table(pool, progress, *, reviewer, publications=None, entry_keys=None,
                        papers=None, page_size=10):
    """Display a live table and return its controller for progress/export cells."""
    from IPython.display import display
    session = TableSession(pool, progress, reviewer=reviewer, publications=publications,
                           entry_keys=entry_keys, papers=papers)
    table = LabelingTable(session, page_size=page_size)
    display(table.root)
    return table


# ------------------------------------------------------------------------
# Notebook tool
# ------------------------------------------------------------------------


@dataclass
class AnnotationConfig:
    task: str = 'personal'
    member: str = ''
    reviewer: str = ''
    bibtex: str = ''
    references: str = ''
    output: str = ''
    plan: str = ''
    doi: str = ''
    auto_run: str = ''
    checkpoint: str = ''
    reference_snapshots: str = ''
    publications: str = ''
    excluded: str = ''
    seed: int = 42
    page_size: int = 10


@dataclass
class PreparedAnnotation:
    pool: object
    progress: Path
    reviewer: str
    publications: list | None
    entry_keys: list | None
    doi: object
    plan_path: Path | None
    notes: list
    temporary: object = None


def _ids(value):
    return [item for item in re.split(r'[\s,;]+', value.strip()) if item]


def _user_id(name):
    """Portable filename ID; display names stay Unicode in the labels."""
    text = unicodedata.normalize('NFKD', name.replace('đ', 'd').replace('Đ', 'D'))
    ascii_name = text.encode('ascii', 'ignore').decode('ascii').lower()
    code = re.sub(r'[^a-z0-9_-]+', '_', ascii_name).strip('_-')
    return code or 'user_' + hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]


def resolve_identity(config):
    if config.task == 'demo':
        return config
    reviewer = config.reviewer.strip() if isinstance(config.reviewer, str) else ''
    if not reviewer or any(not char.isprintable() for char in reviewer):
        raise ValueError('Nhập tên người gán nhãn; có thể dùng tiếng Việt có dấu, không dùng ký tự điều khiển')
    member = config.member.strip() if isinstance(config.member, str) else ''
    if not member:
        if config.task == 'existing':
            raise ValueError('Tiếp tục nhãn cũ: nhập đúng mã lưu tiến độ đã dùng trong kế hoạch gốc')
        member = _user_id(reviewer)
    if not re.fullmatch(r'[A-Za-z0-9_-]+', member):
        raise ValueError('Mã lưu tiến độ chỉ gồm chữ không dấu, số, _ hoặc -; không điền đường dẫn')
    return replace(config, reviewer=reviewer, member=member)


def _file(value, label, *, optional=False, table=False):
    if not value or not str(value).strip():
        if optional:
            return None
        raise ValueError(f'Chưa chọn: {label}')
    if str(value).strip().lower().startswith(('https://', 'http://')):
        raise ValueError(f'{label}: chọn đường dẫn trong Files, không dán link website Drive')
    path = Path(str(value).strip()).expanduser()
    if not (path.is_file() or (table and path.is_dir())):
        raise FileNotFoundError(f'{label}: không tìm thấy {path}')
    return path


def prepare_annotation(config, *, group_members=4):
    """Load and validate a personal/existing/review session without making labels."""
    if config.task == 'demo':
        import tempfile
        temporary = tempfile.TemporaryDirectory(prefix='m3-form-demo-')
        pool = build_candidate_pool(pa.Table.from_pylist([
            dict(arxiv_id='demo-paper', citation_key='a', title='Methods for Reference Matching',
                 authors=['Jane Doe'], year=2024),
            dict(arxiv_id='demo-paper', citation_key='b', title='Another Reference'),
            dict(arxiv_id='demo-empty', citation_key='c', title='No candidates')]),
            pa.Table.from_pylist([
                dict(arxiv_id='demo-paper', ref_arxiv_id='2401.00001',
                     ref_title='Methods for Reference Matching', ref_authors=['Jane Doe'],
                     ref_submission_date='2024-01-02'),
                dict(arxiv_id='demo-paper', ref_arxiv_id='2402.00002',
                     ref_title='Different Subject', ref_authors=['Other Person'])]))
        return PreparedAnnotation(pool, Path(temporary.name) / 'demo.parquet', 'demo', None, None,
            pa.table({'arxiv_id': ['2401.00001'], 'doi': ['10.1234/example']}), None,
            ['Demo dùng dữ liệu giả và thư mục tạm, không ghi vào tiến độ thật.'], temporary)
    if config.task not in ('personal', 'existing', 'review'):
        raise ValueError('Chọn một công việc hợp lệ')
    config = resolve_identity(config)
    if type(config.page_size) is not int or not 1 <= config.page_size <= 50:
        raise ValueError('Số dòng mỗi trang phải từ 1 đến 50')
    if type(config.seed) is not int:
        raise ValueError('Seed phải là số nguyên')
    bib = _file(config.bibtex, 'BibTeX M2', table=True)
    refs = _file(config.references, 'References M1', table=True)
    if not config.output.strip():
        raise ValueError('Chưa chọn thư mục lưu nhãn')
    if config.output.strip().lower().startswith(('http://', 'https://')):
        raise ValueError('Nơi lưu nhãn phải là thư mục, không phải link Drive')
    output = Path(config.output.strip()).expanduser()
    if output.exists() and not output.is_dir():
        raise ValueError('Nơi lưu nhãn phải là thư mục, không phải file')
    doi = _file(config.doi, 'DOI bổ sung', optional=True, table=True)
    plan_path = _file(config.plan, 'Kế hoạch gốc', optional=config.task != 'existing')
    checkpoint_path = _file(config.checkpoint, 'Checkpoint M2', optional=True) if config.task == 'personal' else None
    snapshots_path = _file(config.reference_snapshots, 'Reference snapshots M1', optional=True, table=True) if config.task == 'personal' else None
    auto_path = _file(config.auto_run, 'Thư mục auto', optional=True, table=True) if config.task == 'review' else None
    if config.task == 'personal' and plan_path is not None:
        raise ValueError('Đã chọn kế hoạch gốc: dùng công việc Tiếp tục manual cũ, không tạo mẫu mới')
    pool = build_candidate_pool(bib, refs)
    fingerprint = pool_fingerprint(pool)
    plan = json.loads(plan_path.read_text(encoding='utf-8')) if plan_path else None
    if plan is not None and plan.get('candidate_pool_sha256') != fingerprint:
        raise ValueError('Dữ liệu khác snapshot của kế hoạch. Chọn đúng bảng gốc; không bỏ kiểm tra fingerprint')
    notes = []
    if config.task in ('personal', 'existing'):
        progress = output / 'manual' / f'{config.member}.parquet'
        if config.task == 'personal':
            plan_path = output / 'plans' / f'{config.member}.json'
            plan = personal_manual_plan(pool, plan_path, member=config.member, reviewer=config.reviewer,
                seed=config.seed, group_members=group_members,
                publications=_ids(config.publications) or None,
                excluded_publications=_ids(config.excluded), progress=progress,
                checkpoint=json.loads(checkpoint_path.read_text(encoding='utf-8')) if checkpoint_path else None,
                snapshots=pq.read_table(snapshots_path) if snapshots_path else None)
            notes.extend(plan['warnings'])
            if plan.get('reviewer') != config.reviewer:
                raise ValueError('Mã lưu tiến độ này đã được dùng với tên người gán nhãn khác. '
                                 'Nạp cấu hình cũ nếu là cùng người; người khác cần nhập mã riêng')
        assigned = [a for a in plan['manual_assignments'] if a['owner'] == config.member]
        if not assigned:
            raise ValueError('Thành viên không có phân công trong kế hoạch đã chọn')
        publications = [a['arxiv_id'] for a in assigned]
        keys = [(a['arxiv_id'], k) for a in assigned for k in a['citation_keys']]
    else:
        if auto_path is None or not auto_path.is_dir():
            raise ValueError('Chưa chọn đúng thư mục kết quả auto cần review')
        for name in ('_SUCCESS', 'summary.json', 'auto_labels.parquet'):
            if not (auto_path / name).is_file():
                raise ValueError(f'Thư mục auto thiếu {name}; chưa hoàn tất hoặc chọn sai thư mục')
        from .auto_matcher import verify_auto_output
        report = verify_auto_output(auto_path)
        if report.get('candidate_pool_sha256') != fingerprint:
            raise ValueError('Kết quả auto thuộc snapshot khác dữ liệu đã chọn')
        table = pq.read_table(auto_path / 'auto_labels.parquet')
        if not table.schema.equals(AUTO_LABEL_SCHEMA):
            raise ValueError('Schema auto labels không đúng')
        queue = table.filter(pc.equal(table['label_status'], 'needs_review')).to_pylist()
        if not queue:
            raise ValueError('Lần chạy auto này không còn entry needs_review')
        keys = [(r['arxiv_id'], r['citation_key']) for r in queue]
        publications = sorted({r['arxiv_id'] for r in queue})
        progress = output / 'review' / auto_path.name / f'{config.member}.parquet'
        notes.append('Review lần chạy: ' + auto_path.name)
    # Validate existing progress before a configuration is accepted by the form.
    session = TableSession(pool, progress, reviewer=config.reviewer,
                            publications=publications, entry_keys=keys, papers=doi)
    if any(r['reviewer'] != config.reviewer for r in session.labels.values()):
        if config.task == 'review':
            raise ValueError('File review đã có nhãn mang tên người khác. Dùng đúng cấu hình đã lưu '
                             'nếu tiếp tục; người mới cần mã lưu tiến độ riêng')
        notes.append('File có nhãn mang mã reviewer khác trước đây; giữ nguyên nguồn của nhãn cũ. '
                     'Kiểm tra đúng thành viên/nơi lưu trước khi sửa.')
    return PreparedAnnotation(pool, progress, config.reviewer, publications, keys, doi, plan_path, notes)


class PathPicker:
    """Browse one directory at a time; never scan a whole Drive recursively."""

    def __init__(self, field, *, start, kind='file'):
        import ipywidgets as w
        self.field, self.kind = field, kind
        self.location = w.Text(value=str(start), description='Thư mục:', layout=w.Layout(width='95%'))
        self.items = w.Select(options=[], rows=9, layout=w.Layout(width='95%'))
        self.message = w.HTML()
        go, up, open_item, select, cancel = [w.Button(description=x) for x in
            ('Đi đến', 'Lên một cấp', 'Mở thư mục', 'Dùng lựa chọn', 'Đóng')]
        go.on_click(lambda _: self.refresh())
        up.on_click(lambda _: self._go(Path(self.location.value).parent))
        open_item.on_click(lambda _: self._open())
        select.on_click(lambda _: self._select())
        cancel.on_click(lambda _: self.close())
        self.root = w.VBox([w.HTML('Chọn thư mục để xem nội dung, sau đó chọn file/thư mục cần dùng. '
            'Có thể dán đường dẫn trực tiếp vào biểu mẫu, không cần duyệt.'), self.location,
            w.HBox([go, up, open_item, select, cancel]), self.items, self.message])
        self.refresh()

    def _go(self, path):
        self.location.value = str(path)
        self.refresh()

    def refresh(self):
        from itertools import islice
        try:
            path = Path(self.location.value).expanduser()
            if not path.is_dir():
                raise ValueError('Đường dẫn duyệt phải là thư mục')
            children = list(islice(path.iterdir(), 501))
            limited = len(children) > 500
            choices = []
            for child in children[:500]:
                if child.is_dir():
                    choices.append(('📁 ' + child.name, str(child)))
                elif self.kind != 'directory' and child.suffix.lower() in ('.json', '.parquet'):
                    choices.append(('📄 ' + child.name, str(child)))
            self.items.options = sorted(choices, key=lambda item: item[0].casefold())
            self.message.value = ('Chỉ hiện 500 mục đầu. Dán đường dẫn file trực tiếp nếu chưa thấy.'
                                  if limited else 'Chọn mục rồi bấm Dùng lựa chọn; Mở thư mục để đi sâu hơn.')
        except (OSError, ValueError) as exc:
            self.items.options = []
            self.message.value = _text(str(exc))

    def _open(self):
        if self.items.value and Path(self.items.value).is_dir():
            self._go(Path(self.items.value))

    def _select(self):
        path = Path(self.items.value) if self.items.value else Path(self.location.value)
        if self.kind == 'directory' and not path.is_dir():
            self.message.value = 'Mục này yêu cầu chọn thư mục.'
            return
        if self.kind == 'file' and not path.is_file():
            self.message.value = 'Mục này yêu cầu chọn file, không phải thư mục.'
            return
        self.field.value = str(path)
        self.close()

    def close(self):
        _close_widgets([self.root])


class AnnotationNotebook:
    """Configuration form and labeling table owned by one live notebook controller."""

    def __init__(self, *, group_members=4, start_directory=None):
        import ipywidgets as w
        self.group_members = group_members
        self.start_directory = Path(start_directory or Path.cwd())
        self.table = self.prepared = self.config = self.picker = None
        self.temporary = None
        self.closed = False
        self.fields = {}
        self.task = w.Dropdown(description='Công việc:', options=[
            ('Bắt đầu manual trên dữ liệu riêng', 'personal'),
            ('Tiếp tục manual với kế hoạch gốc', 'existing'),
            ('Review kết quả auto', 'review'), ('Thử giao diện bằng dữ liệu giả', 'demo')],
            layout=w.Layout(width='95%'), style={'description_width': '170px'})
        self.reviewer = w.Text(description='Tên người gán nhãn:', placeholder='Tự nhập tên của bạn, có thể dùng tiếng Việt có dấu',
            layout=w.Layout(width='95%'), style={'description_width': '170px'})
        self.member = w.Text(description='Mã lưu tiến độ:',
            placeholder='Người mới: để trống để tạo từ tên; nhãn cũ: nhập đúng mã đã dùng',
            layout=w.Layout(width='95%'), style={'description_width': '170px'})
        self.member.observe(lambda _: self._invalidate(), names='value')
        self.task.observe(self._task_changed, names='value')
        self.reviewer.observe(lambda _: self._invalidate(), names='value')
        self.path_rows = {}
        for name, label, kind in [
            ('bibtex', 'BibTeX M2', 'table'), ('references', 'References M1', 'table'),
            ('output', 'Thư mục lưu nhãn', 'directory'), ('plan', 'Kế hoạch gốc JSON', 'file'),
            ('doi', 'DOI bổ sung (tùy chọn)', 'table'), ('auto_run', 'Thư mục kết quả auto', 'directory'),
            ('checkpoint', 'Checkpoint M2 (tùy chọn)', 'file'),
            ('reference_snapshots', 'Reference snapshots (tùy chọn)', 'table')]:
            field = w.Text(description=label + ':', placeholder='Dán Copy path hoặc bấm Chọn…',
                layout=w.Layout(width='85%'), style={'description_width': '220px'})
            field.observe(lambda _: self._invalidate(), names='value')
            button = w.Button(description='Chọn…', layout=w.Layout(width='80px'))
            button.on_click(lambda _, f=field, k=kind: self._browse(f, k))
            self.fields[name] = field
            self.path_rows[name] = w.HBox([field, button])
        self.publications = w.Textarea(description='5 bài tự chọn:', placeholder='Để trống để tự chọn theo seed; hoặc nhập đúng 5 ID',
            layout=w.Layout(width='95%', height='65px'), style={'description_width': '220px'})
        self.excluded = w.Textarea(description='Bài cần loại:', placeholder='ID đã thuộc auto hoặc phần việc khác; cách nhau bằng dấu phẩy/xuống dòng',
            layout=w.Layout(width='95%', height='65px'), style={'description_width': '220px'})
        self.seed = w.IntText(value=42, description='Seed:')
        self.page_size = w.BoundedIntText(value=10, min=1, max=50, description='Dòng/trang:')
        for control in (self.publications, self.excluded, self.seed, self.page_size):
            control.observe(lambda _: self._invalidate(), names='value')
        self.personal_options = w.VBox([self.publications, self.excluded,
            self.path_rows['checkpoint'], self.path_rows['reference_snapshots'], self.seed])
        self.advanced_box = w.VBox([self.personal_options, self.page_size],
                                   layout=w.Layout(display='none'))
        self.advanced_toggle = w.ToggleButton(description='Hiện tùy chọn nâng cao',
                                               layout=w.Layout(width='240px'))
        self.advanced_toggle.observe(self._toggle_advanced, names='value')
        self.save_profile = w.Checkbox(value=True, description='Lưu cấu hình tại thư mục nhãn để mở lại lần sau')
        self.profile = w.Text(description='File cấu hình đã lưu:', placeholder='Tùy chọn: .../notebook_profiles/<mã_lưu>.json',
            layout=w.Layout(width='85%'), style={'description_width': '220px'})
        choose_profile = w.Button(description='Chọn…', layout=w.Layout(width='80px'))
        choose_profile.on_click(lambda _: self._browse(self.profile, 'file'))
        load = w.Button(description='Nạp cấu hình')
        load.on_click(lambda _: self._load_profile())
        self.open_button = w.Button(description='Kiểm tra & mở bảng', button_style='primary',
                                     layout=w.Layout(width='210px'))
        self.open_button.on_click(lambda _: self.open())
        self.status = w.HTML()
        self.explanation = w.HTML()
        self.browser_area = w.VBox()
        self.table_area = w.VBox()
        self.report_area = w.VBox()
        self.root = w.VBox([w.HTML('<h3>Thiết lập phiên gán nhãn</h3>'
            'Điền thông tin trong biểu mẫu; không sửa các cell Python. Các ô dữ liệu đều để trống.'),
            w.HBox([self.profile, choose_profile, load]), self.task, self.reviewer, self.member, self.explanation,
            self.path_rows['bibtex'], self.path_rows['references'], self.path_rows['doi'],
            self.path_rows['output'], self.path_rows['plan'], self.path_rows['auto_run'],
            self.advanced_toggle, self.advanced_box, self.save_profile,
            self.open_button, self.status, self.browser_area, self.table_area, self.report_area])
        self._task_changed(None)

    def _toggle_advanced(self, change):
        self.advanced_box.layout.display = '' if change['new'] else 'none'
        self.advanced_toggle.description = ('Ẩn tùy chọn nâng cao' if change['new']
                                            else 'Hiện tùy chọn nâng cao')

    def _invalidate(self):
        if self.table is not None and not self.table.closed:
            self.table.close()
            self.table_area.children = ()
            self.status.value = 'Cấu hình đã đổi. Bấm Kiểm tra & mở bảng để áp dụng; nhãn cũ đã lưu được giữ.'
        self.prepared = None

    def _task_changed(self, _):
        task = self.task.value
        self._invalidate()
        self.path_rows['plan'].layout.display = '' if task == 'existing' else 'none'
        self.path_rows['auto_run'].layout.display = '' if task == 'review' else 'none'
        self.personal_options.layout.display = '' if task == 'personal' else 'none'
        for name in ('bibtex', 'references', 'output'):
            self.path_rows[name].layout.display = 'none' if task == 'demo' else ''
        self.explanation.value = {
            'personal': 'Người mới/data riêng: chọn hai bảng và nơi lưu nhãn. Tạo 5 bài × 20 entry, '
                        'lần sau nạp lại kế hoạch cá nhân. Chọn manual trước khi chạy auto.',
            'existing': 'Đã có nhãn: chọn kế hoạch gốc và thư mục cha chứa manual/ trước đây. '
                        'Giữ đúng mã thành viên. Không tạo lại mẫu 5 bài.',
            'review': 'Chọn đúng dữ liệu của lần chạy auto và thư mục auto có _SUCCESS. '
                      'Không cần kế hoạch manual. Review được lưu riêng theo lần chạy.',
            'demo': 'Không cần điền đường dẫn hoặc tên. Demo không ghi vào tiến độ thật.',
        }[task]

    def _browse(self, field, kind):
        if self.picker:
            self.picker.close()
        entered = Path(field.value).expanduser() if field.value.strip() else self.start_directory
        start = entered if entered.is_dir() else entered.parent
        if not start.is_dir():
            start = self.start_directory
        self.picker = PathPicker(field, start=start, kind=kind)
        self.browser_area.children = (self.picker.root,)

    def current_config(self):
        task = self.task.value
        data = {name: field.value.strip() for name, field in self.fields.items()}
        # Hidden controls from a different task must never affect this one.
        if task != 'existing':
            data['plan'] = ''
        if task != 'review':
            data['auto_run'] = ''
        if task != 'personal':
            data['checkpoint'] = data['reference_snapshots'] = ''
        return AnnotationConfig(task=task, member=self.member.value, reviewer=self.reviewer.value.strip(),
            publications=self.publications.value, excluded=self.excluded.value,
            seed=self.seed.value, page_size=self.page_size.value, **data)

    def _save_profile(self, config):
        path = Path(config.output) / 'notebook_profiles' / f'{config.member}.json'
        with _exclusive_progress(path):
            _write_plan(path, dict(schema_version=2, configuration=asdict(config)))
        self.profile.value = str(path)
        return path

    def _load_profile(self):
        try:
            path = _file(self.profile.value, 'File cấu hình')
            data = json.loads(path.read_text(encoding='utf-8'))
            if data.get('schema_version') not in (1, 2) or not isinstance(data.get('configuration'), dict):
                raise ValueError('File không phải cấu hình của công cụ gán nhãn')
            config = AnnotationConfig(**data['configuration'])
            if config.task not in ('personal', 'existing', 'review', 'demo'):
                raise ValueError('Công việc trong cấu hình không hợp lệ')
            if data['schema_version'] == 1 and config.task == 'review':
                # Legacy review files were named after reviewer, not member.
                old_id = config.reviewer
                config.member = old_id if re.fullmatch(r'[A-Za-z0-9_-]+', old_id) else _user_id(old_id)
            config = resolve_identity(config)
            self.task.value, self.member.value = config.task, config.member
            self.reviewer.value = config.reviewer
            for name, field in self.fields.items():
                field.value = getattr(config, name)
            self.publications.value, self.excluded.value = config.publications, config.excluded
            self.seed.value, self.page_size.value = config.seed, config.page_size
            self.status.value = 'Đã nạp cấu hình. Kiểm tra tên/đường dẫn rồi bấm Kiểm tra & mở bảng.'
        except Exception as exc:
            self.status.value = '<b>Chưa nạp được cấu hình:</b> ' + _text(str(exc))

    def open(self):
        self._invalidate()
        self.open_button.disabled = True
        self.status.value = 'Đang kiểm tra file và dựng candidate pool…'
        try:
            config = resolve_identity(self.current_config())
            if config.task != 'demo':
                self.member.value = config.member
                self.reviewer.value = config.reviewer
            prepared = prepare_annotation(config, group_members=self.group_members)
            session = TableSession(prepared.pool, prepared.progress, reviewer=prepared.reviewer,
                publications=prepared.publications, entry_keys=prepared.entry_keys, papers=prepared.doi)
            table = LabelingTable(session, page_size=config.page_size)
            self.table, self.prepared, self.config = table, prepared, config
            self.temporary = prepared.temporary
            self.table_area.children = (table.root,)
            message = '<b>Đã mở bảng.</b> Tiến độ: ' + _text(str(prepared.progress))
            if prepared.plan_path:
                message += '<br>Kế hoạch: ' + _text(str(prepared.plan_path))
            message += ''.join('<br>Lưu ý: ' + _text(note) for note in prepared.notes)
            if self.save_profile.value and config.task != 'demo':
                try:
                    message += '<br>Cấu hình lần sau: ' + _text(str(self._save_profile(config)))
                except Exception as exc:
                    message += '<br>Không lưu được cấu hình phụ: ' + _text(str(exc))
            self.status.value = message
        except Exception as exc:
            self.status.value = '<b>Chưa mở được bảng:</b> ' + _text(str(exc))
        finally:
            self.open_button.disabled = False

    def show_progress(self):
        import ipywidgets as w
        if self.table is None or self.prepared is None:
            self.report_area.children = (w.HTML('Điền biểu mẫu và bấm Kiểm tra & mở bảng trước.'),)
            return
        try:
            self.table.session.refresh()
            rows = self.table.session.progress_rows()
            html = ('<h4>Tiến độ đã lưu</h4><table><tr><th>Bài báo</th><th>Xác nhận</th>'
                    '<th>Được chọn</th><th>Chưa gán</th></tr>' + ''.join(
                f'<tr><td>{_text(r["arxiv_id"])}</td><td>{r["confirmed"]}</td>'
                f'<td>{r["selected_entries"]}</td><td>{r["pending"]}</td></tr>' for r in rows) + '</table>')
            html += f'<p>Tổng xác nhận: {sum(r["confirmed"] for r in rows)}/{len(self.table.session.keys)}</p>'
            if self.config.task in ('personal', 'existing'):
                html += f'<p>Bài đạt ≥20 nhãn: {sum(r["confirmed"] >= 20 for r in rows)}/{len(rows)}</p>'
            self.report_area.children = (w.HTML(html),)
        except Exception as exc:
            self.report_area.children = (w.HTML('<b>Lỗi đọc tiến độ:</b> ' + _text(str(exc))),)

    def finish(self):
        import ipywidgets as w
        if self.table is None or self.prepared is None:
            self.report_area.children = (w.HTML('Chưa mở bảng; không có phiên để kết thúc.'),)
            return
        self.show_progress()
        self.table.close()
        message = '<b>Đã đóng bảng.</b> Nhãn đã chọn được lưu ngay, không cần chạy auto lại.'
        if self.prepared.progress.is_file():
            with pq.ParquetFile(self.prepared.progress) as file:
                message += f'<br>Số nhãn trong file: {file.metadata.num_rows}'
            message += '<br>File gửi người tổng hợp: ' + _text(str(self.prepared.progress))
            if self.prepared.plan_path:
                message += '<br>Kế hoạch gửi kèm: ' + _text(str(self.prepared.plan_path))
        else:
            message += '<br>Chưa có quyết định xác nhận, nên chưa tạo file nhãn.'
        self.status.value = message

    def close(self):
        if self.table:
            self.table.close()
        if self.picker:
            self.picker.close()
        _close_widgets([self.root])
        self.closed = True


def main():
    import sys
    commands = {'plan': _plan_cli}
    if len(sys.argv) > 1 and sys.argv[1] in commands:
        command = sys.argv.pop(1)
        return commands[command]()
    if len(sys.argv) > 1 and sys.argv[1] in ('-h', '--help'):
        print('Additional commands: plan')
    return _labeling_cli()


if __name__ == '__main__':
    main()
