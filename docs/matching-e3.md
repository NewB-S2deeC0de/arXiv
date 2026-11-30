# Milestone 3 evaluation and publishing

Run these commands from the project root. The module commands use PowerShell
line continuations and require the dependencies in `src/requirements.txt`.

```powershell
python -m pip install -r src/requirements.txt
$env:PYTHONPATH = "src"
$m1 = "runtime/exports/EXPORT_ID"
$m2 = "runtime/parsed"
$m3 = "runtime/matching"
$labels = "$m3/groundtruth.parquet"
$splits = "$m3/e1_handoff/publication_split.parquet"
```

Set `$m1` and `$m2` to the agreed group-wide crawl and parser outputs.
Before release, compare their paper coverage with the assigned ranges and
record the selected snapshot for each range and any crawl or parse failures.
E2 and E3 use the same input tables. A directory search in E2 selects one
verified snapshot, so pass the agreed `references.parquet` path explicitly.
The [frozen E1 handoff](https://github.com/NewB-S2deeC0de/arXiv/tree/d7bb40ad9e3b1841e11846941c5c1bf3ff7118a9/runtime/matching)
provides [ground truth](https://github.com/NewB-S2deeC0de/arXiv/blob/d7bb40ad9e3b1841e11846941c5c1bf3ff7118a9/runtime/matching/groundtruth.parquet),
the [publication split](https://github.com/NewB-S2deeC0de/arXiv/blob/d7bb40ad9e3b1841e11846941c5c1bf3ff7118a9/runtime/matching/e1_handoff/publication_split.parquet),
and the [manifest with their SHA-256 digests](https://github.com/NewB-S2deeC0de/arXiv/blob/d7bb40ad9e3b1841e11846941c5c1bf3ff7118a9/runtime/matching/e1_handoff/manifest.json).
Verify these digests after copying the files to the paths above. The
[integration contract](https://github.com/NewB-S2deeC0de/arXiv/blob/d7bb40ad9e3b1841e11846941c5c1bf3ff7118a9/runtime/matching/e1_handoff/provenance/integration_contract.json)
records the corpus sources and the pending merged `elements` and `hierarchy` tables.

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
partition. If E1 supplies just the four-column ground truth, omit
`--splits` in all commands. E2 and E3 derive the same publication map from
the labels and reject conflicting assignments. If a selected-publication
list is available separately, use it to check coverage before training.
E2 fits TF-IDF vocabulary and IDF only on titles associated with
train publications and transforms validation and test titles with that fit.
Use strings for identifiers and true Parquet nulls for absent ground truth
or candidates. Keep the model's order in the five candidate columns. A row
must contain exactly the smaller of five and the number of distinct eligible
references for that publication. Unfilled ranks follow all ranked candidates.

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
The report gives the MRR@5, number of labelled entries, and number of
labelled entries with no match independently for
`valid` and `test`. A labelled entry with null ground truth contributes zero
and counts toward the denominator. An entry absent from the labels file
is excluded from the score.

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
