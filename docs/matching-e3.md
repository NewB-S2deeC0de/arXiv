# E1 handoff for E2/E3

The source repository contains code, tests generated from synthetic records,
documentation and the release locator `config/matching-e1-release.json`.
Real data stays in a separate data release. Do not add runtime Parquet, manual
labels, plans, evidence archives or generated reports to Git.

## Pinned internal release

Release `e1-d7bb40a` preserves the original 400 manual labels, 595,650 auto
labels, all plans, evidence and publication partitions byte-for-byte.
The locator pins `handoff.zip` and its internal manifest by SHA256. Its
`download_url` points to the exact [uploaded ZIP](https://drive.google.com/file/d/1mJhvG6HmVOAyIU4VwNEIzhGCeThbN5lL/view).
The archive was downloaded without browser authentication and matched the
pinned SHA256. Drive file content can be replaced; the pinned hash rejects
changed bytes instead of silently accepting a different release.

Fetch directly using the locator (or supply `--archive` for an existing copy):

```bash
PYTHONPATH=src python -m matching.groundtruth fetch-handoff --locator config/matching-e1-release.json --out runtime/matching
PYTHONPATH=src python -m matching.groundtruth verify-handoff --verify runtime/matching --mode strict --bibtex /corpus/m2/bibtex.parquet --references /corpus/m1/references.parquet --papers /corpus/m1/papers.parquet
```

PowerShell: set `$env:PYTHONPATH = 'src'` before the Python commands.
The second command performs deep verification only when all three corpus
tables are supplied and their hashes match. Without them, verification says
`corpus_validation: not_requested`.

For future group exports with multiple retained-evidence cases, assemble a
new portable release with `matching.groundtruth assemble-handoff --export
<group-export> --freeze <freeze> --out <new-release>`. The versioned case
inventory covers each member/publication/held key exactly once, pins every
source archive and acceptance, and is checked against real references during
deep verification. The published historical single-case ZIP is unchanged.

## Split and evaluation contract

The [official M3 Data Modeling section](https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/matching/)
states that holdout counts are per member. For four members, valid and test
each contain four manual and four auto publications. Hiếu reports TA accepted
4+4. Keep seed 42 and the existing partition; this review does not authorize
a replacement split or the reuse of predictions from a different partition.

Use `runtime/matching/e1_handoff/publication_split.parquet` for publication
assignment. Before metrics, inner join predictions to labeled keys using
`(arxiv_id, citation_key, partition)`. A null target on a labeled key is a
confirmed no-match, whereas an absent key is unlabeled. Do not remove all
null targets as missing labels. Keep the nine-column predictions schema.

The internal `groundtruth.parquet` is not a seventh official HF table. The
Dataset Card must expose exactly the six prescribed tables: `papers`,
`references`, `elements`, `hierarchy`, `bibtex`, `predictions`. E3 owns the final
Dataset Card and publication; synchronize its fixed release URLs and SHA256
with the locator after group upload. No live Dataset Card was edited here.

## Remaining integration gates

- Recover Kiên's actual M2 manifest from the original snapshot; do not fabricate
  it. Until then, the preserved release documents reduced source assurance.
- Merge and checksum-pin elements/hierarchy from the same M2 snapshots as the
  BibTeX inputs, checking ID collisions and hierarchy foreign keys.
- Complete the agreed human QC and report manual-only/auto-only denominators.
  Auto labels are silver, and pending QC is not an accuracy result.
- Benchmark and run the complete E2/E3 pipeline before publishing MRR.

Removing data from the final source tree does not erase previous Git history.
The group/TA must choose an acceptable merge/history approach. No force push
or history rewrite is part of this change.
