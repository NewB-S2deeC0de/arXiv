"""Stage the six final Parquet tables and upload them to Hugging Face."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import yaml

from crawler.export import PAPER_SCHEMA, REFERENCE_SCHEMA
from crawler.storage import digest
from parser.contract import BIBTEX_SCHEMA, ELEMENTS_SCHEMA, HIERARCHY_SCHEMA

from .metrics import evaluation_report
from .release import (TABLE_GROUPS, add_run_mode, read_json, receipt_path, snapshot,
                      verify_prediction_receipt, verify_release)
from .validate_predictions import PREDICTIONS_SCHEMA, validate_predictions


DEFAULT_CARD = Path(__file__).resolve().parents[2] / "docs" / "huggingface" / "README.md"
PACKAGE_MANIFEST = "package_manifest.json"
ARXIV_ID = re.compile(r"(?:[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}|[a-zA-Z][a-zA-Z0-9_.-]*/[0-9]{2}(?:0[1-9]|1[0-2])[0-9]{3})")
PUBLISHED_PAPER_SCHEMA = pa.schema([
    field for field in PAPER_SCHEMA if field.name not in {"venue_source", "discovery_status"}
])


def _dictionary_field(schema, name):
    index = schema.get_field_index(name)
    field = schema.field(index).with_type(pa.dictionary(pa.int32(), pa.string()))
    return schema.set(index, field)


SCHEMAS = {
    "papers": PUBLISHED_PAPER_SCHEMA,
    "references": REFERENCE_SCHEMA,
    "elements": _dictionary_field(ELEMENTS_SCHEMA, "kind"),
    "hierarchy": HIERARCHY_SCHEMA,
    "bibtex": _dictionary_field(BIBTEX_SCHEMA, "entry_type"),
    "predictions": PREDICTIONS_SCHEMA,
}


def _write_shards(source, destination, schema, shard_rows):
    destination.mkdir(parents=True)
    parquet = pq.ParquetFile(source)
    for index, batch in enumerate(
        parquet.iter_batches(batch_size=shard_rows, columns=schema.names)
    ):
        table = pa.Table.from_batches([batch]).select(schema.names).cast(schema)
        pq.write_table(table, destination / f"part-{index:05d}.parquet")
    if not any(destination.iterdir()):
        pq.write_table(schema.empty_table(), destination / "part-00000.parquet")


def stage_dataset(destination, m1_export, m2_output, predictions, splits, labels, card,
                  shard_rows=50_000, *, mrr_report=None, release_root=None):
    if destination.exists():
        raise ValueError(f"Choose a new staging path: {destination} already exists")
    if shard_rows <= 0:
        raise ValueError("--shard-rows must be positive")
    sources = {
        "papers": m1_export / "papers.parquet",
        "references": m1_export / "references.parquet",
        **{name: m2_output / f"{name}.parquet" for name in ("elements", "hierarchy", "bibtex")},
        "predictions": predictions,
    }
    if release_root is not None and splits is None:
        raise ValueError("Release staging requires --splits")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as work:
        work = Path(work)
        input_dir = work / "inputs"
        input_dir.mkdir()
        sources = {name: snapshot(path, input_dir / f"{name}.parquet") for name, path in sources.items()}
        labels = snapshot(labels, input_dir / "labels.parquet")
        splits = snapshot(splits, input_dir / "splits.parquet") if splits is not None else None
        if not pq.read_schema(sources["predictions"]).equals(PREDICTIONS_SCHEMA):
            raise ValueError("predictions: expected the final M3 schema")
        provenance = {"mode": "development"}
        if release_root is not None:
            release = verify_release(release_root, labels=labels, splits=splits,
                                     **{name: sources[name] for name in TABLE_GROUPS})
            lineage = verify_prediction_receipt(
                read_json(receipt_path(predictions)), sources["predictions"], release,
            )
            provenance = {"mode": "release", "release": release, "prediction_receipt": lineage}
        evaluation = evaluation_report(sources["predictions"], labels, splits)
        source_hashes = {name: digest(sources[name]) for name in TABLE_GROUPS}
        if mrr_report is not None and read_json(mrr_report) != evaluation:
            raise ValueError("MRR report does not match the predictions, labels, split or scores")
        staged = work / "dataset"
        source_counts = {}
        for name, schema in SCHEMAS.items():
            source_counts[name] = pq.ParquetFile(sources[name]).metadata.num_rows
            _write_shards(sources[name], staged / "data" / name, schema, shard_rows)
        provenance.update(evaluation=evaluation, corpus_sha256=source_hashes)
        card_text = card.read_text(encoding="utf-8-sig").rstrip()
        (staged / "README.md").write_text(
            card_text + "\n\n## Evaluation provenance\n\n```json\n"
            + json.dumps(provenance, indent=2) + "\n```\n", encoding="utf-8",
        )
        shards = _check_package(staged)
        counts = {
            name: sum(pq.ParquetFile(path).metadata.num_rows for path in paths)
            for name, paths in shards.items()
        }
        if source_counts != counts:
            raise ValueError(f"Sharding changed row counts: expected {source_counts}, got {counts}")
        _check_relations(shards, Path(work) / "integrity.sqlite")
        data = staged / "data"
        validate_predictions(data / "predictions", splits, data / "bibtex", data / "references", labels)
        manifest = {
            **provenance, "row_counts": counts, "checksums": _package_checksums(staged, shards),
        }
        (staged / PACKAGE_MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        staged.rename(destination)


def _check_card(path):
    if not path.is_file():
        raise ValueError("Dataset Card README.md is missing")
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    try:
        if not lines or lines[0] != "---":
            raise ValueError("missing YAML front matter")
        metadata = yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))
        configs = metadata["configs"]
        names = [config["config_name"] for config in configs]
        if len(names) != len(SCHEMAS) or set(names) != SCHEMAS.keys():
            raise ValueError("expected one config per table")
        for config in configs:
            expected = [{"split": "train", "path": f"data/{config['config_name']}/*.parquet"}]
            if config["data_files"] != expected:
                raise ValueError(f"wrong data_files for {config['config_name']}")
    except (ValueError, TypeError, KeyError, yaml.YAMLError) as error:
        raise ValueError(f"Invalid Dataset Card: {error}") from error


def _check_package(directory):
    _check_card(directory / "README.md")
    data = directory / "data"
    if not data.is_dir() or {path.name for path in data.iterdir()} != SCHEMAS.keys():
        raise ValueError(f"Expected exactly these tables under data/: {', '.join(SCHEMAS)}")
    tables = {}
    for name, schema in SCHEMAS.items():
        shards = sorted((data / name).glob("*.parquet"))
        if not shards:
            raise ValueError(f"Missing Parquet shards for {name}")
        for shard in shards:
            if not pq.read_schema(shard).equals(schema):
                raise ValueError(f"Unexpected schema in {shard}")
        tables[name] = shards
    return tables


def _check_relations(shards, index):
    # A disk-backed index keeps large element and hierarchy tables out of RAM.
    columns = {
        "papers": ["arxiv_id"],
        "references": ["arxiv_id", "ref_arxiv_id"],
        "elements": ["arxiv_id", "element_id"],
        "hierarchy": ["arxiv_id", "version", "element_id", "parent_id"],
        "bibtex": ["arxiv_id", "citation_key"],
    }
    with closing(sqlite3.connect(index)) as db:
        db.create_function("valid_arxiv", 1, lambda value: int(bool(ARXIV_ID.fullmatch(value or ""))))
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE papers (arxiv_id TEXT PRIMARY KEY NOT NULL CHECK (valid_arxiv(arxiv_id)));
            CREATE TABLE "references" (arxiv_id TEXT NOT NULL REFERENCES papers,
                ref_arxiv_id TEXT NOT NULL CHECK (valid_arxiv(ref_arxiv_id)),
                PRIMARY KEY (arxiv_id, ref_arxiv_id));
            CREATE TABLE elements (arxiv_id TEXT NOT NULL REFERENCES papers,
                element_id TEXT NOT NULL UNIQUE CHECK (trim(element_id) <> ''),
                PRIMARY KEY (arxiv_id, element_id));
            CREATE TABLE hierarchy (arxiv_id TEXT NOT NULL, version INTEGER NOT NULL CHECK (version > 0),
                element_id TEXT NOT NULL, parent_id TEXT NOT NULL CHECK (element_id <> parent_id),
                PRIMARY KEY (arxiv_id, version, element_id, parent_id),
                FOREIGN KEY (arxiv_id, element_id) REFERENCES elements,
                FOREIGN KEY (arxiv_id, parent_id) REFERENCES elements);
            CREATE TABLE bibtex (arxiv_id TEXT NOT NULL REFERENCES papers,
                citation_key TEXT NOT NULL CHECK (trim(citation_key) <> ''),
                PRIMARY KEY (arxiv_id, citation_key));
        """)
        for name, keys in columns.items():
            placeholders = ", ".join("?" for _ in keys)
            for path in shards[name]:
                try:
                    for batch in pq.ParquetFile(path).iter_batches():
                        rows = batch.select(keys).to_pylist()
                        if name == "references":
                            for row in rows:
                                if not ARXIV_ID.fullmatch(row["ref_arxiv_id"] or ""):
                                    raise ValueError(
                                        f"references: {row['arxiv_id']!r} has invalid arXiv ID "
                                        f"{row['ref_arxiv_id']!r}"
                                    )
                        db.executemany(
                            f'INSERT INTO "{name}" VALUES ({placeholders})',
                            (tuple(row[key] for key in keys) for row in rows),
                        )
                except sqlite3.IntegrityError as error:
                    raise ValueError(f"{name}: integrity violation in {path.name}: {error}") from error


def _package_checksums(directory, shards):
    paths = [directory / "README.md", *(path for paths in shards.values() for path in paths)]
    return {path.relative_to(directory).as_posix(): digest(path) for path in paths}


def _verified_package(directory):
    shards = _check_package(directory)
    manifest_path = directory / PACKAGE_MANIFEST
    if not manifest_path.is_file():
        raise ValueError(f"{PACKAGE_MANIFEST} is missing. Stage the dataset before uploading.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    checksums = _package_checksums(directory, shards)
    if not isinstance(manifest, dict) or manifest.get("checksums") != checksums:
        raise ValueError("Staged package files differ from the validated manifest")
    return shards, manifest


def extract_member_dataset(directory, member_papers, destination):
    """Filter a validated group package by the citing papers in one M1 snapshot."""
    if destination.exists():
        raise ValueError(f"Choose a new staging path: {destination} already exists")
    shards, manifest = _verified_package(directory)
    papers = pq.read_table(member_papers, columns=["arxiv_id"])["arxiv_id"]
    if not len(papers) or papers.null_count or pc.count_distinct(papers).as_py() != len(papers):
        raise ValueError("Member papers must contain unique, non-null publication IDs")
    papers = papers.cast(pa.string())
    group_papers = pq.read_table(shards["papers"], columns=["arxiv_id"])["arxiv_id"]
    missing = papers.filter(pc.invert(pc.is_in(papers, value_set=group_papers)))
    if len(missing):
        raise ValueError(f"Member publications absent from the group package: {missing[:5].to_pylist()}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as work:
        staged = Path(work) / "dataset"
        counts = {}
        for name, paths in shards.items():
            table_dir = staged / "data" / name
            table_dir.mkdir(parents=True)
            counts[name] = 0
            index = 0
            for path in paths:
                table = pq.read_table(path)
                table = table.filter(pc.is_in(table["arxiv_id"], value_set=papers))
                if table.num_rows:
                    pq.write_table(table, table_dir / f"part-{index:05d}.parquet")
                    counts[name] += table.num_rows
                    index += 1
            if index == 0:
                pq.write_table(SCHEMAS[name].empty_table(), table_dir / "part-00000.parquet")
        scope = {
            "member_papers_sha256": digest(member_papers),
            "publication_count": len(papers),
            "evaluation_scope": "group",
        }
        card = (directory / "README.md").read_text(encoding="utf-8")
        (staged / "README.md").write_text(
            card.rstrip() + "\n\n## Publication scope\n\n"
            + f"This package contains {len(papers):,} publications from one member's M1 snapshot. "
            + "The evaluation above was computed over the full group validation and test sets.\n",
            encoding="utf-8",
        )
        member_shards = _check_package(staged)
        member_manifest = {
            **manifest, "scope": scope, "row_counts": counts,
            "checksums": _package_checksums(staged, member_shards),
        }
        (staged / PACKAGE_MANIFEST).write_text(
            json.dumps(member_manifest, indent=2) + "\n", encoding="utf-8",
        )
        staged.rename(destination)


def upload_dataset(directory, repo_id):
    _, manifest = _verified_package(directory)
    if manifest.get("mode") != "release":
        raise ValueError("Upload requires a package staged in release mode")
    with TemporaryDirectory(dir=Path(directory).resolve().parent) as work:
        staged = snapshot(directory, Path(work) / "dataset")
        _, copied_manifest = _verified_package(staged)
        if copied_manifest != manifest:
            raise ValueError("Package manifest changed during upload preparation")
        _upload_verified(staged, repo_id, copied_manifest)


def _upload_verified(directory, repo_id, manifest):
    from huggingface_hub import HfApi

    checksums = manifest["checksums"]
    api = HfApi()
    url = api.create_repo(repo_id, repo_type="dataset", private=False, exist_ok=True)
    info = api.repo_info(url.repo_id, repo_type="dataset")
    if info.private:
        raise ValueError(f"{url.repo_id} already exists as a private dataset")
    expected = checksums.keys() - {"README.md"}
    remote_shards = {
        path for path in api.list_repo_files(url.repo_id, repo_type="dataset")
        if path.startswith("data/") and path.endswith(".parquet")
    }
    if remote_shards - expected:
        raise ValueError("Target contains Parquet shards absent from staging. Use a clean "
                         "dataset repository or reconcile those files before uploading.")
    commit = api.upload_folder(
        repo_id=url.repo_id, repo_type="dataset", folder_path=directory,
        allow_patterns=["README.md", *sorted(expected)],
        commit_message="Publish the six arXiv project tables",
        parent_commit=info.sha,
    )
    print(json.dumps({"dataset_url": str(url), "commit_url": commit.commit_url}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("--dataset-dir", type=Path, required=True)
    stage.add_argument("--m1-export", type=Path, required=True)
    stage.add_argument("--m2-output", type=Path, required=True)
    stage.add_argument("--predictions", type=Path, required=True)
    stage.add_argument("--splits", type=Path, help="Frozen E1 split, otherwise derive it from --labels")
    stage.add_argument("--labels", type=Path, required=True)
    stage.add_argument("--mrr-report", type=Path, help="Verify an existing report against this package")
    stage.add_argument("--card", type=Path, default=DEFAULT_CARD)
    stage.add_argument("--shard-rows", type=int, default=50_000)
    add_run_mode(stage)
    extract = commands.add_parser("extract-member")
    extract.add_argument("--group-dir", type=Path, required=True)
    extract.add_argument("--member-papers", type=Path, required=True)
    extract.add_argument("--dataset-dir", type=Path, required=True)
    upload = commands.add_parser("upload")
    upload.add_argument("--dataset-dir", type=Path, required=True)
    upload.add_argument("--repo-id", required=True)
    args = parser.parse_args()
    try:
        if args.command == "stage":
            stage_dataset(args.dataset_dir, args.m1_export, args.m2_output, args.predictions,
                          args.splits, args.labels, args.card, args.shard_rows,
                          mrr_report=args.mrr_report, release_root=args.release_root)
            print(args.dataset_dir)
        elif args.command == "extract-member":
            extract_member_dataset(args.group_dir, args.member_papers, args.dataset_dir)
            print(args.dataset_dir)
        else:
            upload_dataset(args.dataset_dir, args.repo_id)
    except (ImportError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
