"""Build and validate the final M3 predictions table."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq


PARTITIONS = {"train", "valid", "test"}
ENTRY_KEY = ("arxiv_id", "citation_key")
CANDIDATE_COLUMNS = tuple(f"cand_{rank}" for rank in range(1, 6))
GROUNDTRUTH = "groundtruth_arxiv_id"
PREDICTIONS_SCHEMA = pa.schema([
    pa.field("arxiv_id", pa.string(), nullable=False),
    pa.field("partition", pa.dictionary(pa.int32(), pa.string()), nullable=False),
    pa.field("citation_key", pa.string(), nullable=False),
    pa.field(GROUNDTRUTH, pa.string()),
    *(pa.field(name, pa.string()) for name in CANDIDATE_COLUMNS),
])


def _index(rows, columns, name):
    indexed = {}
    for row in rows:
        key = tuple(row[column] for column in columns)
        if any(not isinstance(value, str) or not value.strip() for value in key):
            raise ValueError(f"{name}: invalid key {key!r}")
        if key in indexed:
            raise ValueError(f"{name}: duplicate key {key!r}")
        indexed[key] = row
    return indexed


def _require_keys(actual, expected, name):
    missing = expected - actual
    extra = actual - expected
    if missing or extra:
        raise ValueError(
            f"{name}: {len(missing)} missing keys {sorted(missing)[:3]!r}, "
            f"{len(extra)} unexpected keys {sorted(extra)[:3]!r}"
        )


def read_partitions(splits):
    split_rows = pq.read_table(splits, columns=["arxiv_id", "partition"]).to_pylist()
    partitions = {
        paper_id: row["partition"]
        for (paper_id,), row in _index(split_rows, ("arxiv_id",), "splits").items()
    }
    if not partitions:
        raise ValueError("splits: no publications")
    for paper_id, partition in partitions.items():
        if not isinstance(partition, str) or partition not in PARTITIONS:
            raise ValueError(f"splits: {paper_id!r} has invalid partition {partition!r}")
    return partitions


def _read_expected_entries(partitions, bibtex):
    """Read the BibTeX keys covered by the supplied publication map."""
    bibtex_rows = pq.read_table(
        bibtex, columns=list(ENTRY_KEY),
        filters=[("arxiv_id", "in", list(partitions))],
    ).to_pylist()
    entries = set(_index(bibtex_rows, ENTRY_KEY, "bibtex"))
    _require_keys({paper_id for paper_id, _ in entries}, partitions.keys(), "split publications")
    return entries


def read_labels(path, partitions=None):
    columns = [*ENTRY_KEY, GROUNDTRUTH]
    if partitions is not None and "partition" in pq.read_schema(path).names:
        columns.append("partition")
    labels = _index(pq.read_table(path, columns=columns).to_pylist(), ENTRY_KEY, "labels")
    if partitions is not None:
        for (paper, key), row in labels.items():
            if paper not in partitions:
                raise ValueError(f"labels: {(paper, key)!r} is outside the publication split")
            if "partition" in row and row["partition"] != partitions[paper]:
                raise ValueError(f"labels: {(paper, key)!r} has wrong partition {row['partition']!r}")
    return labels


def read_matching_scope(splits, labels):
    """Read the frozen split or recover it from four-column E1 ground truth."""
    if splits is not None:
        partitions = read_partitions(splits)
        return partitions, read_labels(labels, partitions) if labels is not None else None
    if labels is None or "partition" not in pq.read_schema(labels).names:
        raise ValueError("Supply --splits or E1 ground truth with a partition column")
    columns = [*ENTRY_KEY, GROUNDTRUTH, "partition"]
    labelled = _index(pq.read_table(labels, columns=columns).to_pylist(), ENTRY_KEY, "labels")
    partitions = {}
    for (paper, _), row in labelled.items():
        partition = row["partition"]
        if not isinstance(partition, str) or partition not in PARTITIONS:
            raise ValueError(f"labels: {paper!r} has invalid partition {partition!r}")
        if partitions.setdefault(paper, partition) != partition:
            raise ValueError(f"labels: {paper!r} has conflicting partitions")
    if not partitions:
        raise ValueError("labels: no publications")
    return partitions, labelled


def _validate_table(table, partitions, entries, references, labels=None):
    if not table.schema.equals(PREDICTIONS_SCHEMA):
        raise ValueError(f"predictions: expected schema\n{PREDICTIONS_SCHEMA}\ngot\n{table.schema}")
    predictions = _index(table.to_pylist(), ENTRY_KEY, "predictions")
    _require_keys(predictions.keys(), entries, "predictions")
    if labels is not None:
        _require_keys(labels.keys(), labels.keys() & entries, "labels")
    pools = {paper: set() for paper in partitions}
    for row in pq.read_table(
        references, columns=["arxiv_id", "ref_arxiv_id"],
        filters=[("arxiv_id", "in", list(partitions))],
    ).to_pylist():
        ref = row["ref_arxiv_id"]
        if ref is not None and ref.strip():
            pools[row["arxiv_id"]].add(ref)
    for key, row in predictions.items():
        if row["partition"] != partitions[key[0]]:
            raise ValueError(f"predictions: {key!r} has wrong partition {row['partition']!r}")
        if labels is not None:
            label = labels.get(key)
            target = label[GROUNDTRUTH] if label is not None else None
            if row[GROUNDTRUTH] != target:
                raise ValueError(f"predictions: {key!r} has ground truth different from labels")
        candidates = [row[column] for column in CANDIDATE_COLUMNS if row[column] is not None]
        if len(candidates) != len(set(candidates)):
            raise ValueError(f"predictions: {key!r} contains duplicate candidates")
        for column in (GROUNDTRUTH, *CANDIDATE_COLUMNS):
            candidate = row[column]
            if candidate is not None and candidate not in pools[key[0]]:
                raise ValueError(
                    f"predictions: {key!r} {column}={candidate!r} is outside its reference pool"
                )
        expected_count = min(len(CANDIDATE_COLUMNS), len(pools[key[0]]))
        if len(candidates) != expected_count:
            raise ValueError(f"predictions: {key!r} expected {expected_count} candidates, got {len(candidates)}")
        if [row[column] for column in CANDIDATE_COLUMNS[:expected_count]] != candidates:
            raise ValueError(f"predictions: {key!r} has null padding before a ranked candidate")
    return table.num_rows


def validate_predictions(predictions, splits, bibtex, references, labels=None):
    partitions, labelled = read_matching_scope(splits, labels)
    entries = _read_expected_entries(partitions, bibtex)
    return _validate_table(pq.read_table(predictions), partitions, entries, references, labelled)


def build_predictions(output, splits, bibtex, references, labels, rankings, *, model_output=False,
                      release_root=None):
    if release_root is None:
        return _build_predictions(output, splits, bibtex, references, labels, rankings, model_output)
    from .release import (digest, read_json, receipt_path, snapshot, verify_release,
                          verify_training, write_receipt)

    if not model_output or splits is None:
        raise ValueError("Release build requires --model-output and --splits")
    output, rankings = Path(output), Path(rankings)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as directory:
        work = Path(directory)
        sources = {
            name: snapshot(path, work / f"{name}.parquet")
            for name, path in dict(splits=splits, bibtex=bibtex, references=references, labels=labels).items()
        }
        raw = snapshot(rankings, work / "raw.parquet")
        release = verify_release(release_root, **sources)
        training = read_json(rankings.parent / "training_manifest.json")
        verify_training(training, release)
        if (training["predictions_raw_sha256"] != digest(raw)
                or training["model_sha256"] != digest(rankings.parent / "lgbm_model.txt")):
            raise ValueError("Raw predictions or model checksum differs from the training receipt")
        staged = work / "predictions.parquet"
        count = _build_predictions(staged, **sources, rankings=raw, model_output=True)
        receipt = {"schema_version": 1, "status": "complete", "training": training,
                   "predictions_sha256": digest(staged)}
        staged.replace(output)
        write_receipt(receipt_path(output), receipt)
    return count


def _build_predictions(output, splits, bibtex, references, labels, rankings, model_output):
    partitions, labelled = read_matching_scope(splits, labels)
    entries = _read_expected_entries(partitions, bibtex)
    if model_output:
        raw = pq.read_table(rankings)
        _require_keys(set(raw.column_names), set(PREDICTIONS_SCHEMA.names), "model output columns")
        table = raw.select(PREDICTIONS_SCHEMA.names).cast(PREDICTIONS_SCHEMA)
    else:
        ranked = _index(
            pq.read_table(rankings, columns=[*ENTRY_KEY, *CANDIDATE_COLUMNS]).to_pylist(),
            ENTRY_KEY, "rankings",
        )
        _require_keys(ranked.keys(), entries, "rankings")
        rows = [
            {
                "arxiv_id": key[0],
                "partition": partitions[key[0]],
                "citation_key": key[1],
                GROUNDTRUTH: labelled.get(key, {}).get(GROUNDTRUTH),
                **{column: ranked[key][column] for column in CANDIDATE_COLUMNS},
            }
            for key in sorted(entries)
        ]
        table = pa.Table.from_pylist(rows, schema=PREDICTIONS_SCHEMA)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "predictions.parquet"
        pq.write_table(table, staged)
        count = _validate_table(pq.read_table(staged), partitions, entries, references, labelled)
        staged.replace(output)
    return count


def main():
    from .release import add_run_mode

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--predictions", type=Path, help="Validate an existing table")
    mode.add_argument("--output", type=Path, help="Build and validate the table at this path")
    parser.add_argument("--splits", type=Path, help="Frozen E1 split, otherwise derive it from --labels")
    parser.add_argument("--bibtex", type=Path, required=True)
    parser.add_argument("--references", type=Path, required=True)
    parser.add_argument("--labels", type=Path)
    ranking_source = parser.add_mutually_exclusive_group()
    ranking_source.add_argument("--rankings", type=Path)
    ranking_source.add_argument("--model-output", type=Path, help="E2 predictions_raw.parquet")
    add_run_mode(parser, required=False)
    args = parser.parse_args()
    sources = (args.splits, args.bibtex, args.references)
    try:
        if args.output:
            if not args.dev and args.release_root is None:
                parser.error("--output requires --release-root or --dev")
            if args.labels is None or (args.rankings is None and args.model_output is None):
                parser.error("--output requires --labels and either --rankings or --model-output")
            count = build_predictions(
                args.output, *sources, args.labels, args.rankings or args.model_output,
                model_output=args.model_output is not None,
                release_root=args.release_root,
            )
        else:
            if args.release_root is not None:
                parser.error("--release-root is used with --output")
            if args.rankings is not None or args.model_output is not None:
                parser.error("--rankings and --model-output are only used with --output")
            count = validate_predictions(args.predictions, *sources, args.labels)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Validated {count:,} prediction rows")


if __name__ == "__main__":
    main()
