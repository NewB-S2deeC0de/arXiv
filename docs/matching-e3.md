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
confirmed no-match, whereas an absent key is unlabeled. MRR@5 includes only
matching labels with a non-null target and reports excluded no-match labels
as `n_no_match`. Keep all BibTeX entries of split publications in the
nine-column predictions schema.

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

## Run E2 and package the predictions

Set the paths below to the agreed group-wide M1 and M2 exports. Run from the
project root after verifying the E1 handoff against these tables.

```powershell
python -m pip install -r src/requirements.txt
$env:PYTHONPATH = "src"
$m1 = "runtime/corpus/m1"
$m2 = "runtime/corpus/m2"
$m3 = "runtime/matching"
$labels = "$m3/groundtruth.parquet"
$splits = "$m3/e1_handoff/publication_split.parquet"
```

Train and rank with E2:

```powershell
python -m matching.model `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --elements "$m2/elements.parquet" --groundtruth "$labels" `
  --splits "$splits" --output-dir "$m3"
```

Build and validate the final table:

```powershell
python -m matching.validate_predictions `
  --output "$m3/predictions.parquet" --splits "$splits" `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --labels "$labels" --model-output "$m3/predictions_raw.parquet"
```

To validate a final table supplied by the matching team, replace
`--output` with `--predictions` and omit `--model-output`. If the ranking
file contains only `arxiv_id`, `citation_key`, and the five candidate
columns, pass it with `--rankings` when building the final table.

Generate the MRR@5 report after validation succeeds:

```powershell
python -m matching.metrics `
  --predictions "$m3/predictions.parquet" --labels "$labels" `
  --splits "$splits" `
  --out "$m3/mrr_report.json"
```

Evaluation checks the partition of every prediction against the split.
The report gives MRR@5 and the number of matching queries independently for
`valid` and `test`. Each matching query whose target is absent from the top
five contributes zero. The report counts labelled no-match entries separately
and excludes them and unlabelled entries from the denominator. A partition
with no matching queries has no MRR@5 and the command fails.

Stage the publishable Parquet shards and the [Dataset Card](huggingface/README.md)
in a new output directory:

```powershell
python -m matching.upload_hf stage `
  --dataset-dir "$m3/hf_dataset" --m1-export "$m1" --m2-output "$m2" `
  --predictions "$m3/predictions.parquet" --splits "$splits" `
  --labels "$labels" --mrr-report "$m3/mrr_report.json"
```

Stage checks cross-table keys, prediction coverage, card paths and row counts.
It exports
the five corpus tables in full, selecting the six publication fields for
`papers`, and partitions each table into shards of at most 50,000 rows by
default. Use `--shard-rows` to set a different row count. Stage recalculates the
evaluation and verifies the supplied report when `--mrr-report` is present.
It records the scores, query counts, no-match counts, and SHA-256 digests of
inputs in both the staged card and the local `package_manifest.json`. Use
`--card` to include versioned links to the E1 inputs actually used and the
corpus provenance for this release. To reproduce scores from a Hub checkout,
point `matching.metrics --predictions` to its `data/predictions` directory and
use the same frozen E1 inputs. Upload verifies staged file digests against
the manifest before contacting the Hub.

Each member extracts the six tables for their assigned publications from
the validated group package. Use the `papers.parquet` from that member's
approved M1 snapshot. All six tables are filtered by the citing
`arxiv_id`, so the referenced paper IDs may extend beyond the member's
range. The card identifies the reported MRR@5 as group-wide.

```powershell
python -m matching.upload_hf extract-member `
  --group-dir "$m3/hf_dataset" --member-papers "path/to/member/M1/papers.parquet" `
  --dataset-dir "$m3/hf_member"
```

Each member authenticates to Hugging Face with their own account and
uploads their extracted package:

```powershell
python -m matching.upload_hf upload `
  --dataset-dir "$m3/hf_member" --repo-id OWNER/DATASET
```

The command prints the dataset and commit URLs. Check the dataset in a
signed-out browser and open all six configs in the Viewer. With the
`datasets` package installed, check streaming:

```python
from datasets import load_dataset

for name in ("papers", "references", "elements", "hierarchy", "bibtex", "predictions"):
    rows = load_dataset("OWNER/DATASET", name, split="train", streaming=True)
    print(name, next(iter(rows), None))
```
