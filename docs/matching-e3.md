# Milestone 3 evaluation and publishing

Run these commands from the project root. The module commands use PowerShell
line continuations and require the dependencies in `src/requirements.txt`.

```powershell
python -m pip install -r src/requirements.txt
$env:PYTHONPATH = "src"
$m1 = "runtime/exports/EXPORT_ID"
$m2 = "runtime/parsed"
$m3 = "runtime/matching"
```

Set `$m1` and `$m2` to the agreed group-wide crawl and parser outputs.
Before release, compare their paper coverage with the assigned ranges and
record the selected snapshot for each range and any crawl or parse failures.
E2 and E3 use the same input tables. A directory search in E2 selects one
verified snapshot, so pass the agreed `references.parquet` path explicitly.
The matching team provides these Parquet files under `$m3`.

| File | Required columns |
| --- | --- |
| `publication_split.parquet` (E1) | `arxiv_id`, `partition` |
| `groundtruth.parquet` (E1) | `arxiv_id`, `citation_key`, `groundtruth_arxiv_id`, `partition` |
| `predictions_raw.parquet` (E2) | All nine prediction columns, with a plain string `partition` |

The split file has one row per participating publication. The model output
covers every BibTeX entry of those publications once. Ground truth contains
only labelled entries and determines the publication partitions in E2.
For the release run, pass the E1 publication split to E2 as a cross-check.
Every publication in that split needs a labelled entry so E2 can assign its
partition. E2 fits TF-IDF vocabulary and IDF only on titles associated with
train publications and transforms validation and test titles with that fit.
Use strings for identifiers and true Parquet nulls for absent ground truth
or candidates. Keep the model's order in the five candidate columns. A row
of null candidates represents an entry with no proposed candidates.

Train and rank with E2:

```powershell
python -m matching.model `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --elements "$m2/elements.parquet" --groundtruth "$m3/groundtruth.parquet" `
  --splits "$m3/publication_split.parquet" --output-dir "$m3"
```

Build and validate the final table:

```powershell
python -m matching.validate_predictions `
  --output "$m3/predictions.parquet" --splits "$m3/publication_split.parquet" `
  --bibtex "$m2/bibtex.parquet" --references "$m1/references.parquet" `
  --labels "$m3/groundtruth.parquet" --model-output "$m3/predictions_raw.parquet"
```

To validate a final table supplied by the matching team, replace
`--output` with `--predictions` and omit `--model-output`. If the ranking
file contains only `arxiv_id`, `citation_key`, and the five candidate
columns, pass it with `--rankings` when building the final table.

Generate the MRR@5 report after validation succeeds:

```powershell
python -m matching.metrics `
  --predictions "$m3/predictions.parquet" --labels "$m3/groundtruth.parquet" `
  --splits "$m3/publication_split.parquet" `
  --out "$m3/mrr_report.json"
```

Evaluation checks the partition of every prediction against the split.
The report gives the MRR@5 and number of labelled entries independently for
`valid` and `test`. A labelled entry with null ground truth contributes zero
and counts toward the denominator. An entry absent from the labels file
is excluded from the score.

Stage the publishable Parquet shards and the [Dataset Card](huggingface/README.md)
in a new output directory:

```powershell
python -m matching.upload_hf stage `
  --dataset-dir "$m3/hf_dataset" --m1-export "$m1" --m2-output "$m2" `
  --predictions "$m3/predictions.parquet" --splits "$m3/publication_split.parquet" `
  --labels "$m3/groundtruth.parquet"
```

Stage checks cross-table keys, prediction coverage, card paths and row counts.
It exports
the five corpus tables in full, selecting the six publication fields for
`papers`, and partitions each table into shards of at most 50,000 rows by
default. Use `--shard-rows` to set a different row count. Use `--card` to
publish a card updated with the release provenance and real scores. Record
the versioned locations or checksums of the E1 split and labels in the release
provenance so others can reconstruct the MRR query set. The local
`package_manifest.json` records counts and checksums. Upload verifies it before
contacting the Hub.

Authenticate to Hugging Face with a write-capable account, then upload to
the designated dataset repo:

```powershell
python -m matching.upload_hf upload `
  --dataset-dir "$m3/hf_dataset" --repo-id OWNER/DATASET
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
