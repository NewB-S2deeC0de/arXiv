"""Stage the six final Parquet tables and upload them to Hugging Face."""

import argparse
import json
import math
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

from .metrics import METRIC_VERSION, evaluation_report
from .release import (TABLE_GROUPS, add_run_mode, is_hex_digest, package_release_pins,
                      publication_ids_digest, read_json, receipt_path, snapshot,
                      verify_prediction_lineage, verify_prediction_receipt, verify_release)
from .validate_predictions import PREDICTIONS_SCHEMA, validate_predictions


DEFAULT_CARD = Path(__file__).resolve().parents[2] / "docs" / "huggingface" / "README.md"
PACKAGE_MANIFEST = "package_manifest.json"
PROVENANCE_HEADING = "\n\n## Evaluation provenance\n\n"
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


def stage_dataset(destination, m1_export, m2_output, predictions, splits, labels, card=None,
                  shard_rows=50_000, *, mrr_report=None, release_root=None, intermediate=None):
    """Stage a group intermediate; an explicit card opts into group publication."""
    if intermediate is None:
        intermediate = card is None
    if intermediate and card is not None:
        raise ValueError("Intermediate staging does not accept a Dataset Card")
    if not intermediate and card is None:
        raise ValueError("Group publication requires an explicit Dataset Card")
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
        provenance = {"schema_version": 1, "mode": "development", "scope": {"kind": "group"}}
        if intermediate:
            provenance["package_kind"] = "intermediate_group"
        if release_root is not None:
            release = verify_release(release_root, labels=labels, splits=splits,
                                     **{name: sources[name] for name in TABLE_GROUPS})
            lineage = verify_prediction_receipt(
                read_json(receipt_path(predictions)), sources["predictions"], release,
            )
            provenance.update(mode="release", release=release, prediction_receipt=lineage)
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
        card_text = None if intermediate else card.read_text(encoding="utf-8-sig").rstrip()
        if card_text is not None:
            (staged / "README.md").write_text(card_text + "\n", encoding="utf-8")
        shards = _check_package(staged, require_card=not intermediate)
        counts = {
            name: sum(pq.ParquetFile(path).metadata.num_rows for path in paths)
            for name, paths in shards.items()
        }
        if source_counts != counts:
            raise ValueError(f"Sharding changed row counts: expected {source_counts}, got {counts}")
        _check_relations(shards, Path(work) / "integrity.sqlite")
        data = staged / "data"
        validate_predictions(data / "predictions", splits, data / "bibtex", data / "references", labels)
        manifest = _write_package_manifest(staged, shards, card_text, {**provenance, "row_counts": counts})
        if release_root is not None:
            _verify_release_package(staged, shards, manifest)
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


def _check_package(directory, *, require_card=True):
    if require_card:
        _check_card(directory / "README.md")
    elif (directory / "README.md").exists():
        raise ValueError("Intermediate group package must not contain a Dataset Card")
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


def _package_checksums(directory, shards, *, include_card=True):
    paths = [path for paths in shards.values() for path in paths]
    if include_card:
        paths.insert(0, directory / "README.md")
    return {path.relative_to(directory).as_posix(): digest(path) for path in paths}


def _provenance_block(manifest):
    payload = {**manifest, "checksums": {
        name: value for name, value in manifest["checksums"].items() if name != "README.md"
    }}
    return PROVENANCE_HEADING + "```json\n" + json.dumps(payload, indent=2, sort_keys=True) + "\n```\n"


def _write_package_manifest(directory, shards, card, provenance):
    manifest = {**provenance, "checksums": _package_checksums(directory, shards, include_card=card is not None)}
    if card is not None:
        card_path = directory / "README.md"
        card_path.write_text(card.rstrip() + _provenance_block(manifest), encoding="utf-8")
        manifest["checksums"]["README.md"] = digest(card_path)
    (directory / PACKAGE_MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _paper_ids(paths):
    column = pq.read_table(paths, columns=["arxiv_id"])["arxiv_id"].cast(pa.string())
    if not len(column) or column.null_count or pc.count_distinct(column).as_py() != len(column):
        raise ValueError("Papers must contain unique, non-null publication IDs")
    return column


def _check_evaluation(evaluation):
    for part in ("valid", "test"):
        summary = evaluation.get(part)
        pools = summary.get("by_label_pool") if isinstance(summary, dict) else None
        if not isinstance(pools, dict) or pools.keys() != {"manual", "auto"}:
            raise ValueError("Package evaluation is missing the label-pool breakdown")
        totals = {}
        for name, bucket in {"overall": summary, **pools}.items():
            fields = ("n_labelled", "n_matching", "n_no_match")
            if not isinstance(bucket, dict) or any(type(bucket.get(key)) is not int or bucket[key] < 0
                                                   for key in fields):
                raise ValueError("Invalid package evaluation counts")
            labelled, matching, no_match = (bucket[key] for key in fields)
            score = bucket.get("mrr_at_5")
            diagnostic = bucket.get("mrr_at_5_matching_only")
            if (labelled != matching + no_match or (name == "overall" and not labelled)
                    or (labelled and (type(score) not in (int, float) or not 0 <= score <= 1))
                    or (not labelled and score is not None)
                    or (matching and (type(diagnostic) not in (int, float) or not 0 <= diagnostic <= 1))
                    or (not matching and diagnostic is not None)
                    or not math.isclose((score or 0) * labelled, (diagnostic or 0) * matching)):
                raise ValueError("Invalid package evaluation scores or denominators")
            totals[name] = (score or 0) * labelled
        if (any(summary[key] != sum(bucket[key] for bucket in pools.values()) for key in fields)
                or not math.isclose(totals["overall"], totals["manual"] + totals["auto"])):
            raise ValueError("Package evaluation pools do not add up to the overall score")


def _verify_release_package(directory, shards, manifest):
    release, tables, pins = package_release_pins()
    if manifest.get("schema_version") != 1 or manifest.get("release") != release:
        raise ValueError("Package does not match the approved release pins")
    if manifest.get("corpus_sha256") != {name: tables[name]["sha256"] for name in TABLE_GROUPS}:
        raise ValueError("Package corpus checksums do not match the approved release")
    receipt = manifest.get("prediction_receipt")
    verify_prediction_lineage(receipt, release)
    evaluation = manifest.get("evaluation")
    if (not isinstance(evaluation, dict) or evaluation.get("metric_version") != METRIC_VERSION
            or evaluation.get("inputs") != {
                "predictions_sha256": receipt["predictions_sha256"],
                "labels_sha256": release["inputs_sha256"]["labels"],
                "split": "publication_split", "split_sha256": release["inputs_sha256"]["splits"],
            }):
        raise ValueError("Package evaluation does not match the prediction receipt or metric version")
    _check_evaluation(evaluation)
    counts = {name: sum(pq.ParquetFile(path).metadata.num_rows for path in files)
              for name, files in shards.items()}
    if manifest.get("row_counts") != counts:
        raise ValueError("Package row counts differ from shards")
    ids = publication_ids_digest(_paper_ids(shards["papers"]).to_pylist())
    training_counts = receipt["training"].get("counts", {})
    prediction_count = training_counts.get("predictions") if isinstance(training_counts, dict) else None
    if type(prediction_count) is not int or prediction_count < 0:
        raise ValueError("Invalid training prediction count")
    scope = manifest.get("scope")
    if scope == {"kind": "group"}:
        expected = {name: tables[name]["rows"] for name in TABLE_GROUPS}
        expected["predictions"] = prediction_count
        if counts != expected or ids != pins["group_publication_ids_sha256"]:
            raise ValueError("Package does not cover the approved group corpus")
    else:
        if not isinstance(scope, dict) or not isinstance(scope.get("member"), str):
            raise ValueError("Invalid official package scope")
        member = pins["members"].get(scope["member"])
        if (member is None or scope != {
                "kind": "member", "member": scope["member"], "evaluation_scope": "group",
                "member_papers_sha256": member["papers_sha256"],
                "publication_count": member["publication_count"],
                "publication_ids_sha256": member["publication_ids_sha256"],
                "group_manifest_sha256": scope.get("group_manifest_sha256"),
                } or not is_hex_digest(scope["group_manifest_sha256"])
                or counts["papers"] != member["publication_count"] or ids != member["publication_ids_sha256"]
                or counts["predictions"] > prediction_count
                or any(counts[name] > tables[name]["rows"] for name in TABLE_GROUPS)):
            raise ValueError("Package does not match its approved member assignment")
    if manifest.get("package_kind") == "intermediate_group":
        if scope != {"kind": "group"}:
            raise ValueError("Intermediate package must have group scope")
        return
    card = (directory / "README.md").read_text(encoding="utf-8")
    if not card.endswith(_provenance_block(manifest)):
        raise ValueError("Dataset Card provenance differs from the package manifest")


def _verified_package(directory):
    manifest_path = directory / PACKAGE_MANIFEST
    if not manifest_path.is_file():
        raise ValueError(f"{PACKAGE_MANIFEST} is missing. Stage the dataset before uploading.")
    manifest = read_json(manifest_path)
    intermediate = manifest.get("package_kind") == "intermediate_group"
    if intermediate and manifest.get("scope") != {"kind": "group"}:
        raise ValueError("Intermediate package must have group scope")
    shards = _check_package(directory, require_card=not intermediate)
    if manifest.get("checksums") != _package_checksums(directory, shards, include_card=not intermediate):
        raise ValueError("Staged package files differ from the validated manifest")
    if manifest.get("mode") == "release":
        _verify_release_package(directory, shards, manifest)
    return shards, manifest


def _member_dataset_card(group_card, member, paper_ids, counts):
    """Describe the extracted data rather than inheriting group-wide claims."""
    frontmatter = (group_card.split("---", 2)[1] if group_card is not None else
                   "\n" + yaml.safe_dump({"configs": [
                       {"config_name": name, "data_files": [
                           {"split": "train", "path": f"data/{name}/*.parquet"}]
                        } for name in SCHEMAS]}, sort_keys=False))
    ids = sorted(paper_ids)
    owner = member or "individual member"
    rows = "\n".join(f"| {name} | {counts[name]:,} |" for name in SCHEMAS)
    return f"""---{frontmatter}---

# arXiv Citation Matching — {owner}

## Publication scope

This dataset contains **{len(ids):,} citing publications** assigned to **{owner}**.
The observed minimum and maximum arXiv IDs are `{ids[0]}` and `{ids[-1]}`.
These bounds do not imply that every ID between them is included. Membership
is defined by the exact ID set in the member's approved M1 papers snapshot.
All six tables are filtered by the citing `arxiv_id`. Referenced paper IDs
may lie outside this member's range.

## Tables in this package

| Table | Rows |
| --- | ---: |
{rows}

`papers` contains publication metadata; `references` contains reference
candidates; `elements` contains parsed content; `hierarchy` contains versioned
parent-child edges; `bibtex` contains standardized bibliography entries;
`predictions` contains up to five ranked candidate IDs per matching entry.
Each Hugging Face configuration uses the storage split `train`; the model's
train/valid/test assignment is the `partition` column in `predictions`.
Predictions cover the matching partitions, not necessarily all publications
in this member's corpus. Unfilled candidate ranks are null.

## Sources and model

Sources are arXiv metadata/LaTeX and Semantic Scholar reference metadata.
This package is a subset of the group pipeline, using its shared LightGBM
model and frozen E1 publication split. It is not a separately trained model.
Features compare title token-sort similarity, character TF-IDF, author
surnames, year, DOI and citation occurrence in sentence elements.
TF-IDF is fitted on group training publications only.

## Evaluation scope: full group

The evaluation in the provenance below covers the **full group**, not this
member's subset. No member-specific MRR is claimed. Reproducing the group
score requires group predictions and the internal E1 labels/split.
Official MRR@5 includes labelled no-match entries with score zero and excludes
unlabelled entries. The secondary matching-only score excludes no-match.
Null ground truth in predictions may mean no-match or unlabelled; the E1
label inventory is needed to distinguish them. Ground truth is an internal
artifact, not a seventh published table.

## Limitations and reuse

Auto labels are heuristic silver labels. Auto selection is outcome-dependent,
not an independent random gold sample. Parsing and reference coverage may be
incomplete. No-match is relative to the publication's available candidate pool.
A perfect matching-only score does not demonstrate perfect no-match detection.
Checksums verify artifact identity, not the correctness of every label.

The repository does not establish a single dataset-wide redistribution
license; this card does not assign one. Source-specific rights and attribution
must be checked separately. This dataset is intended for educational and
research work on scientific-document processing and citation matching.

Source and technical feedback: https://github.com/NewB-S2deeC0de/arXiv
(repository Issues, when enabled). No shared contact email is specified.
"""


def extract_member_dataset(directory, member_papers, destination, *, member=None):
    """Filter a verified snapshot of the group package by citing publication."""
    if destination.exists():
        raise ValueError(f"Choose a new staging path: {destination} already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as work:
        work = Path(work)
        group = snapshot(directory, work / "group")
        member_source = snapshot(member_papers, work / "member.parquet")
        shards, manifest = _verified_package(group)
        if manifest.get("scope") != {"kind": "group"}:
            raise ValueError("Extraction requires a group package")
        papers = _paper_ids(member_source)
        papers_hash = digest(member_source)
        ids_hash = publication_ids_digest(papers.to_pylist())
        scope = dict(kind="member", evaluation_scope="group", member_papers_sha256=papers_hash,
                     publication_count=len(papers), publication_ids_sha256=ids_hash,
                     group_manifest_sha256=digest(group / PACKAGE_MANIFEST))
        if manifest.get("mode") == "release":
            _, _, pins = package_release_pins()
            expected = pins["members"].get(member)
            if expected != dict(papers_sha256=papers_hash, publication_count=len(papers),
                                publication_ids_sha256=ids_hash):
                raise ValueError("Member papers do not match the approved assignment")
            scope["member"] = member
        elif member is not None:
            raise ValueError("Official member extraction requires a release group package")
        group_papers = _paper_ids(shards["papers"])
        missing = papers.filter(pc.invert(pc.is_in(papers, value_set=group_papers)))
        if len(missing):
            raise ValueError(f"Member publications absent from the group package: {missing[:5].to_pylist()}")

        staged = work / "dataset"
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
        group_card = (None if manifest.get("package_kind") == "intermediate_group" else
                      (group / "README.md").read_text(encoding="utf-8").rsplit(PROVENANCE_HEADING, 1)[0])
        card = _member_dataset_card(group_card, member, papers.to_pylist(), counts)
        (staged / "README.md").write_text(card + "\n", encoding="utf-8")
        member_shards = _check_package(staged)
        provenance = {key: value for key, value in manifest.items() if key not in ("checksums", "package_kind")}
        child = _write_package_manifest(staged, member_shards, card,
                                        {**provenance, "scope": scope, "row_counts": counts})
        if child["mode"] == "release":
            _verify_release_package(staged, member_shards, child)
        staged.rename(destination)


def upload_dataset(directory, repo_id, *, manifest_sha256=None):
    with TemporaryDirectory(dir=Path(directory).resolve().parent) as work:
        staged = snapshot(directory, Path(work) / "dataset")
        if manifest_sha256 is not None and digest(staged / PACKAGE_MANIFEST) != manifest_sha256:
            raise ValueError("Package manifest differs from the independently recorded SHA-256")
        _, manifest = _verified_package(staged)
        if manifest.get("package_kind") == "intermediate_group":
            raise ValueError("Extract a member package before uploading an intermediate group package")
        if manifest.get("mode") != "release":
            raise ValueError("Upload requires a package staged in release mode")
        _upload_verified(staged, repo_id, manifest)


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
    card_mode = stage.add_mutually_exclusive_group()
    card_mode.add_argument("--card", type=Path,
                           help="Optional: publish the whole group with this card; default is member extraction")
    card_mode.add_argument("--intermediate", action="store_true", default=None,
                           help="Explicitly select the default: group intermediate without a card")
    stage.add_argument("--shard-rows", type=int, default=50_000)
    add_run_mode(stage)
    extract = commands.add_parser("extract-member")
    extract.add_argument("--group-dir", type=Path, required=True)
    extract.add_argument("--member", help="Approved member ID for release extraction")
    extract.add_argument("--member-papers", type=Path, required=True)
    extract.add_argument("--dataset-dir", type=Path, required=True)
    upload = commands.add_parser("upload")
    upload.add_argument("--dataset-dir", type=Path, required=True)
    upload.add_argument("--repo-id", required=True)
    upload.add_argument("--manifest-sha256", help="Verify the staged package against a trusted manifest digest")
    args = parser.parse_args()
    try:
        if args.command == "stage":
            stage_dataset(args.dataset_dir, args.m1_export, args.m2_output, args.predictions,
                          args.splits, args.labels, args.card, args.shard_rows,
                          mrr_report=args.mrr_report, release_root=args.release_root,
                          intermediate=args.intermediate)
            print(args.dataset_dir)
        elif args.command == "extract-member":
            extract_member_dataset(args.group_dir, args.member_papers, args.dataset_dir, member=args.member)
            print(args.dataset_dir)
        else:
            upload_dataset(args.dataset_dir, args.repo_id, manifest_sha256=args.manifest_sha256)
    except (ImportError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
