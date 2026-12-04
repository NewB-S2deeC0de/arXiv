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
assignment. E2 fits the TF-IDF vocabulary and IDF on BibTeX and reference
titles from train publications and uses that index for valid and test.
Before metrics, inner join predictions to labeled keys using
`(arxiv_id, citation_key, partition)`. A null target on a labeled key is a
confirmed no-match, whereas an absent key is unlabeled. All labelled entries
count toward official MRR@5, with no-match entries contributing zero.
Keep all BibTeX entries of split publications in the
nine-column predictions schema.

The internal `groundtruth.parquet` is not a seventh official HF table. The
Dataset Card must expose exactly the six prescribed tables: `papers`,
`references`, `elements`, `hierarchy`, `bibtex`, `predictions`. E3 owns the final
Dataset Card and publication; synchronize its fixed release URLs and SHA256
with the locator after group upload. No live Dataset Card was edited here.

## Corpus used for the E3 run

The E3 run used the four member snapshots in the group Drive. The merged
papers, references, and BibTeX matched the SHA-256 digests in the frozen E1
release. Each member's M2 manifest, including Kiên's recovered manifest,
matched the pinned BibTeX and supplied the checksums for elements and
hierarchy. The merged corpus passed publication and element key checks and
hierarchy foreign-key validation. Auto labels are silver.

Removing data from the final source tree does not erase previous Git history.
The group/TA must choose an acceptable merge/history approach. No force push
or history rewrite is part of this change.

## Run E2 and package the predictions

Set the paths below to the agreed group-wide M1 and M2 exports. Run from the
project root after verifying the E1 handoff against these tables.

```powershell
python -m pip install -r src/requirements.txt
$env:PYTHONPATH = "src"
$m3 = "runtime/matching"
$m1 = "$m3/corpus/m1"
$m2 = "$m3/corpus/m2"
$labels = "$m3/groundtruth.parquet"
$splits = "$m3/e1_handoff/publication_split.parquet"
$run = "$m3/e3-release-run"
```

Use a new run directory. Release mode verifies the frozen E1 labels and
publication split plus all five corpus tables against the tracked release
pins. The corpus pin file also records the four members' M2 manifest and
output checksums. Train and rank with E2:

```powershell
python -m matching.model `
  --release-root "$m3" `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --elements "$m2/elements.parquet" --groundtruth "$labels" `
  --splits "$splits" --output-dir "$run"
```

Build and validate the final table:

```powershell
python -m matching.validate_predictions `
  --release-root "$m3" --output "$run/predictions.parquet" --splits "$splits" `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --labels "$labels" --model-output "$run/predictions_raw.parquet"
```

Build verifies `training_manifest.json` beside the raw predictions and writes
`predictions.receipt.json` beside the final table. Keep the receipts with the
artifacts from the same run. To validate a final table directly, use
`--predictions` and omit `--release-root` and `--model-output`.
To build from a rankings-only input for development, use `--dev --rankings`.

For development with an E1 handoff that contains only four-column ground
truth, omit `--splits` in train, build, metrics, and stage and use `--dev`.
Each command derives the same publication assignment from the existing
`partition` column and rejects duplicate label keys or conflicting
partitions. If there is a separate list of assigned publications, supply it
as `--splits` with columns `arxiv_id` and `partition` to include papers with
BibTeX and no labelled entries. An explicit split also supports
three-column ground truth. Release mode uses the frozen E1 files, including
the `label_pool` column in the separate split.

Generate the MRR@5 report after validation succeeds:

```powershell
python -m matching.metrics `
  --release-root "$m3" --predictions "$run/predictions.parquet" `
  --labels "$labels" --splits "$splits" `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --out "$run/mrr_report.json"
```

Evaluation checks the partition of every prediction against the split.
The report gives MRR@5 and counts of labelled, matching, and no-match queries
for `valid` and `test`. A target absent from the top five contributes zero.
The secondary metric `mrr_at_5_matching_only` uses just labelled queries with
a matching reference. Both scores exclude unlabelled entries. The
`by_label_pool` section reports both metrics for the manual and auto pools.
An empty pool has a null score. A pool with only no-match labels has official
MRR@5 of zero and a null matching-only score. A partition with zero labelled
entries is rejected.

Stage the group intermediate in a new output directory. The default workflow
publishes one dataset per member: the group intermediate has six tables and a
checksummed package manifest, but no Dataset Card and cannot be uploaded directly.

```powershell
python -m matching.upload_hf stage `
  --release-root "$m3" --dataset-dir "$run/hf_dataset" `
  --m1-export "$m1" --m2-output "$m2" `
  --predictions "$run/predictions.parquet" --splits "$splits" `
  --labels "$labels" --mrr-report "$run/mrr_report.json"
```

Stage checks cross-table keys, prediction coverage and row counts.
It exports
the five corpus tables in full, selecting the six publication fields for
`papers`, and partitions each table into shards of at most 50,000 rows by
default. Use `--shard-rows` to set a different row count. Stage recalculates the
evaluation and verifies the supplied report when `--mrr-report` is present.
It records the scores, query counts, no-match counts, input hashes, E1
release, and training receipt in the package manifest. Each
invocation reads from a private copy of the files it processes. Reserve
temporary space for the input copies and staged output. Upload requires a
publishable release package and verifies the staged digests before contacting the Hub.
For the uncommon case of publishing the entire group, explicitly pass
`--card path/to/README.md` to stage. Only that opt-in workflow creates a group
Dataset Card. `--intermediate` remains an explicit alias for the default and
cannot be combined with `--card`.
For development data, pass `--dev` to train, build, metrics, and stage.
To reproduce the group score from shards, use `matching.metrics --dev` with
the group prediction shards and the same frozen E1 labels, split, BibTeX, and
references.

Each member extracts the six tables for their assigned publications from
the validated group package. Supply the member ID and the `papers.parquet`
from that member's approved M1 snapshot. The command checks both the exact ID
set from the frozen E1 publication provenance and the M1 file checksum
against `config/matching-e3-package.json`. All six tables are filtered by the citing
`arxiv_id`, so the referenced paper IDs may extend beyond the member's
range. Extraction creates the Dataset Card once, after filtering, using the
member ID, exact publication count, observed ID bounds and actual row counts
of all six tables. It does not copy the group's descriptive body or present
group counts as member counts. The card identifies reported MRR@5 as group-wide;
no member-specific metric is claimed. The final card is included in the package
checksum before upload. Do not edit the generated README in place; re-extract
into a new output directory after any card-generator changes.

Existing group packages with cards remain readable by `extract-member`; they
do not need to be trained or staged again just to generate member cards.
Changing only the packaging module does not require retraining: retain the
verified prediction and training receipts. Use the committed packaging code
through the normal checkout, not a manual Python-file replacement in Colab.

```powershell
python -m matching.upload_hf extract-member `
  --group-dir "$run/hf_dataset" --member Tan --member-papers "path/to/member/M1/papers.parquet" `
  --dataset-dir "$run/hf_member"
```

The following SHA-256 digests identify the verified local packages in
`runtime/matching/e3-all-labelled-verified`. Each digest covers the package
manifest, including its exact shard inventory and checksums.

| Package | Manifest SHA-256 |
|---|---|
| group | `9847350d401dc46adf8f19110eb6e814a5f3429919a36aade81e3b8ee1353125` |
| Hieu | `13c150903eef5142b1b69ce35457bb8f9b6bd4745501636f98604bb8be677a75` |
| Tan | `e277f9911d676aaf788e111a97ea8e97acd261f64d790aa66cdc3cab7b5e13bf` |
| kien | `6333f604a8396fc842418236f2ddaff3a3b139f113e5284bcd5600cd7efdcdea` |
| theanh | `b588c5592c83ecaef84a2bb3097472771474e31031c23b7b0ee55c1363557a17` |

Use the digest for the approved package when uploading. For example, Tan's
verified package uses the following command.

```powershell
python -m matching.upload_hf upload `
  --dataset-dir "$m3/e3-all-labelled-verified/hf_members/Tan" --repo-id OWNER/DATASET `
  --manifest-sha256 e277f9911d676aaf788e111a97ea8e97acd261f64d790aa66cdc3cab7b5e13bf
```

The command prints the dataset and commit URLs. Check the dataset in a
signed-out browser and open all six configs in the Viewer. With the
`datasets` package installed, check streaming:

```python
from datasets import load_dataset

for name in ("papers", "references", "elements", "hierarchy", "bibtex", "predictions"):
    rows = load_dataset("OWNER/DATASET", name, revision="PUBLISHED_COMMIT_SHA", split="train", streaming=True)
    print(name, next(iter(rows), None))
```
