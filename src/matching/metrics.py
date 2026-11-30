

"""Calculate entry-weighted MRR@5 for validation and test."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq

from crawler.storage import digest

from .validate_predictions import (
    CANDIDATE_COLUMNS,
    ENTRY_KEY,
    GROUNDTRUTH,
    PREDICTIONS_SCHEMA,
    _index,
    _require_keys,
    read_matching_scope,
)


def reciprocal_rank_at_5(groundtruth, candidates):
    if groundtruth is None:
        raise ValueError("reciprocal rank requires a matching ground truth")
    for rank, candidate in enumerate(candidates[:5], start=1):
        if candidate == groundtruth:
            return 1.0 / rank
    return 0.0


def evaluate_predictions(predictions, labels, splits=None):
    table = pq.read_table(predictions)
    if not table.schema.equals(PREDICTIONS_SCHEMA):
        raise ValueError("predictions: expected the final M3 schema")
    rows = _index(table.to_pylist(), ENTRY_KEY, "predictions")
    partitions, labelled = read_matching_scope(splits, labels)
    _require_keys(labelled.keys(), labelled.keys() & rows.keys(), "labels")
    _require_keys({paper for paper, _ in rows}, partitions.keys(), "prediction publications")
    totals = {"valid": 0.0, "test": 0.0}
    counts = dict.fromkeys(totals, 0)
    no_match = dict.fromkeys(totals, 0)
    for key, row in rows.items():
        label = labelled.get(key)
        target = label[GROUNDTRUTH] if label is not None else None
        if row[GROUNDTRUTH] != target:
            raise ValueError(f"predictions: {key!r} has ground truth different from labels")
        partition = partitions[key[0]]
        if row["partition"] != partition:
            raise ValueError(f"predictions: {key!r} has wrong partition {row['partition']!r}")
        if partition == "train" or label is None:
            continue
        if target is None:
            no_match[partition] += 1
            continue
        candidates = [row[column] for column in CANDIDATE_COLUMNS]
        counts[partition] += 1
        totals[partition] += reciprocal_rank_at_5(target, candidates)
    for partition, count in counts.items():
        if count == 0:
            raise ValueError(f"predictions: no matching queries in {partition!r}")
    return {
        partition: {
            "n_queries": count, "n_no_match": no_match[partition],
            "mrr_at_5": totals[partition] / count,
        }
        for partition, count in counts.items()
    }


def evaluation_report(predictions, labels, splits=None):
    predictions = Path(predictions)
    if predictions.is_dir():
        files = (Path(name) for name in pq.ParquetDataset(predictions).files)
        prediction_hashes = {
            "prediction_shards_sha256": {
                path.relative_to(predictions).as_posix(): digest(path) for path in files
            },
        }
    else:
        prediction_hashes = {"predictions_sha256": digest(predictions)}
    return {
        **evaluate_predictions(predictions, labels, splits),
        "inputs": {
            **prediction_hashes,
            "labels_sha256": digest(labels),
            "split": "publication_split" if splits is not None else "groundtruth.partition",
            "split_sha256": digest(splits) if splits is not None else None,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--splits", type=Path, help="Frozen E1 split, otherwise derive it from --labels")
    parser.add_argument("--out", type=Path, default=Path("runtime/matching/mrr_report.json"))
    args = parser.parse_args()
    try:
        report = evaluation_report(args.predictions, args.labels, args.splits)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=args.out.parent) as directory:
            staged = Path(directory) / "mrr_report.json"
            staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            staged.replace(args.out)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(args.out)


if __name__ == "__main__":
    main()
