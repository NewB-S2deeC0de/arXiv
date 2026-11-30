# Research brief — A2 academic poster

## Working title
**From arXiv Crawl to Publication-Level Citation Matching**

Subtitle: *A reproducible M1–M3 pipeline for building grounded citation links*

## Claim discipline
Use only repository-verified numbers from `origin/M3_E1/README.md` and source code. Treat all label-quality claims as pending until `groundtruth.parquet` exists with `status: ready`. Do not present heuristic decisions as accuracy, or `no_match` as a global statement about a paper.

## Research question
How can BibTeX citations be linked to crawled arXiv references at publication scope without leaking candidate similarity into labeling, and how can manual + automatic decisions be merged into a reproducible train/valid/test split?

## Evidence map

| Poster claim | Evidence | Wording constraint |
|---|---|---|
| M1 is version-aware, resumable and checksummed | `README.md`: discovery batching, journal/checkpoint, export manifest, `_SUCCESS` | Describe mechanism, not uptime guarantees |
| Plain TeX source payloads are accepted | `src/crawler/sources.py:46,112`; `tests/test_sources.py`; 13 tests passed in `fix/m1-source-tex` | Say “regression-tested”, not “all source formats solved” |
| M2 parsed 196,178 BibTeX entries | `README.md` real-run table, 24/11/2026 | Pair with checkpoint caveat: 766 failed, 575 empty, 6,990 parsed of 8,357 versions |
| Candidate pool is publication-scoped Cartesian product | `README.md` E1 intro; `src/matching/candidate_pool.py` | “No similarity filter”; entry with zero candidates is not a label |
| 5,600,665 candidate pairs from 89,961 refs with arXiv ID | `README.md` real-run table | Snapshot-specific: `export-8d75eb6e065244d98ac2d45d6c9bdecd` |
| Auto run: 499 publications, 31,808 entries, 919,235 pairs | `README.md` real-run table | Not an accuracy result |
| Heuristic produced 8,018 matched / 23,753 no_match / 37 needs_review | `README.md` real-run table | Call them “decisions”, not “correct predictions” |
| 82 missing titles and 99 missing authors in the 300-entry manual plan | `README.md` real-run notes | Use to motivate source-context review |
| Manual quota for 4 members: 20 publications, 400 labels | `README.md` notebook section; `src/matching/groundtruth.py` | “Pending aggregation” unless 4 files are merged |
| Auto quota: `max(2m, ceil((N-M)/10))` | `README.md` groundtruth section | With N=5,000 and M=15 the run needed 499; with M=20 it is 498 |
| Split is deterministic with seed 42 | `src/matching/groundtruth.py`: `split_publications` | Hash over `(seed, pool_name, publication)`; order-independent |

## Recommended narrative
1. **Problem:** BibTeX entries cite papers without reliable target IDs; naive global matching creates false links.
2. **Data foundation:** M1 crawl/export → M2 BibTeX parse → snapshot fingerprint.
3. **E1 design:** publication-scoped candidate pool; no ranking/confidence shown to labelers.
4. **Decision policy:** DOI-first heuristic, title-token + surname fallback, explicit `needs_review`.
5. **Human-in-the-loop:** 4 labelers × 5 publications × 20 entries; review resolves only unresolved auto cases.
6. **Output contract:** merge → conflict block → quota check → publication-level split → ground truth.
7. **Status:** pipeline and integrity verified; final label quality pending group aggregation.

## Posters claims to avoid
- “98% accurate” / any accuracy number.
- “M2 parse complete” (integrity check passed; parse quality not certified).
- “no_match means the referenced paper is not on arXiv”.
- Private Drive paths, API keys, debug ZIPs, member personal folders.
