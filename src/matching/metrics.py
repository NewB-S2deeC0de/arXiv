

"""Calculate entry-weighted MRR@5 for validation and test."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq

from crawler.storage import digest
from .release import (add_run_mode, read_json, receipt_path, snapshot,
                      verify_prediction_receipt, verify_release)

from .validate_predictions import (
    CANDIDATE_COLUMNS,
    ENTRY_KEY,
    GROUNDTRUTH,
    PREDICTIONS_SCHEMA,
    _index,
    _require_keys,
    read_matching_scope,
    validate_predictions,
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
    pools = {}
    if splits is not None and "label_pool" in pq.read_schema(splits).names:
        pools = {
            row["arxiv_id"]: row["label_pool"]
            for row in pq.read_table(splits, columns=["arxiv_id", "label_pool"]).to_pylist()
        }
        if pools.keys() != partitions.keys() or any(pool not in ("manual", "auto") for pool in pools.values()):
            raise ValueError("Split label_pool must be manual or auto for every publication")
    _require_keys(labelled.keys(), labelled.keys() & rows.keys(), "labels")
    _require_keys({paper for paper, _ in rows}, partitions.keys(), "prediction publications")
    totals = {"valid": 0.0, "test": 0.0}
    counts = dict.fromkeys(totals, 0)
    no_match = dict.fromkeys(totals, 0)
    by_pool = {
        partition: {pool: {"n_queries": 0, "n_no_match": 0, "total": 0.0}
                    for pool in ("manual", "auto")}
        for partition in totals
    }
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
            if pools:
                by_pool[partition][pools[key[0]]]["n_no_match"] += 1
            continue
        candidates = [row[column] for column in CANDIDATE_COLUMNS]
        counts[partition] += 1
        score = reciprocal_rank_at_5(target, candidates)
        totals[partition] += score
        if pools:
            bucket = by_pool[partition][pools[key[0]]]
            bucket["n_queries"] += 1
            bucket["total"] += score
    for partition, count in counts.items():
        if count == 0:
            raise ValueError(f"predictions: no matching queries in {partition!r}")
    report = {
        partition: {
            "n_queries": count, "n_no_match": no_match[partition],
            "mrr_at_5": totals[partition] / count,
        }
        for partition, count in counts.items()
    }
    if pools:
        for partition, buckets in by_pool.items():
            for bucket in buckets.values():
                total = bucket.pop("total")
                count = bucket["n_queries"]
                bucket["mrr_at_5"] = total / count if count else None
            report[partition]["by_label_pool"] = buckets
    return report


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
    parser.add_argument("--bibtex", type=Path, required=True)
    parser.add_argument("--references", type=Path, required=True)
    add_run_mode(parser)
    parser.add_argument("--out", type=Path, default=Path("runtime/matching/mrr_report.json"))
    args = parser.parse_args()
    try:
        if args.release_root is not None and args.splits is None:
            raise ValueError("Release metrics require --splits")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=args.out.parent) as directory:
            work = Path(directory)
            inputs = dict(bibtex=args.bibtex, references=args.references, labels=args.labels,
                          splits=args.splits)
            files = {name: snapshot(path, work / name) for name, path in inputs.items()
                     if path is not None}
            predictions = snapshot(args.predictions, work / "predictions")
            if args.release_root is not None:
                release = verify_release(args.release_root, **files)
                verify_prediction_receipt(read_json(receipt_path(args.predictions)), predictions, release)
            splits = files.get("splits")
            validate_predictions(predictions, splits, files["bibtex"], files["references"], files["labels"])
            report = evaluation_report(predictions, files["labels"], splits)
            staged = work / "mrr_report.json"
            staged.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            staged.replace(args.out)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(args.out)


if __name__ == "__main__":
    main()
