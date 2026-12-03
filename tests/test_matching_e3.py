import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from crawler.export import PAPER_SCHEMA, REFERENCE_SCHEMA
from crawler.storage import digest
from matching.metrics import evaluate_predictions, evaluation_report, reciprocal_rank_at_5
from matching.upload_hf import DEFAULT_CARD, SCHEMAS, extract_member_dataset, stage_dataset, upload_dataset
from matching.validate_predictions import (
    CANDIDATE_COLUMNS,
    PREDICTIONS_SCHEMA,
    build_predictions,
    validate_predictions,
)
from parser.contract import BIBTEX_SCHEMA, ELEMENTS_SCHEMA, HIERARCHY_SCHEMA


def write_rows(path, rows, schema=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


@pytest.fixture
def inputs(tmp_path):
    m1, m2 = tmp_path / "export", tmp_path / "parsed"
    papers = [
        {"arxiv_id": "2410.00001", "partition": "train"},
        {"arxiv_id": "2410.00002", "partition": "valid"},
        {"arxiv_id": "2410.00003", "partition": "test"},
    ]
    train, valid, test = [row["arxiv_id"] for row in papers]
    entries = [
        {"arxiv_id": paper, "citation_key": key, "entry_type": "article"}
        for paper, key in [(train, "shared"), (valid, "shared"),
                           (test, "shared"), (test, "unmatched")]
    ]
    targets = ["1706.00001", "1706.00002", "1706.00003", "1706.00004"]
    labelled = [
        {**entry, "groundtruth_arxiv_id": target}
        for entry, target in zip(entries, [*targets[:3], None])
    ]
    rankings = [
        {**entry, **dict(zip(CANDIDATE_COLUMNS, candidates))}
        for entry, candidates in zip(entries, [
            [targets[0], None, None, None, None],
            [targets[1], None, None, None, None],
            [targets[3], targets[2], None, None, None],
            [targets[3], targets[2], None, None, None],
        ])
    ]
    write_rows(m1 / "papers.parquet", papers + [{"arxiv_id": "2410.99999"}], PAPER_SCHEMA)
    write_rows(m2 / "elements.parquet", [
        {"element_id": "id", "arxiv_id": train, "kind": "document"},
    ], ELEMENTS_SCHEMA)
    write_rows(m2 / "hierarchy.parquet", [], HIERARCHY_SCHEMA)
    return {
        "m1": m1,
        "m2": m2,
        "bibtex": write_rows(m2 / "bibtex.parquet", entries, BIBTEX_SCHEMA),
        "references": write_rows(m1 / "references.parquet", [
            {"arxiv_id": paper, "ref_arxiv_id": target}
            for paper, target in zip([train, valid, test, test], targets)
        ], REFERENCE_SCHEMA),
        "splits": write_rows(tmp_path / "splits.parquet", papers),
        "labels": write_rows(tmp_path / "labels.parquet", labelled),
        "rankings": write_rows(tmp_path / "ranked_candidates.parquet", rankings),
        "output": tmp_path / "predictions.parquet",
    }


def build(files):
    return build_predictions(*(files[key] for key in (
        "output", "splits", "bibtex", "references", "labels", "rankings",
    )))


@pytest.mark.parametrize(("target", "candidates", "score"), [
    ("a", ["a"], 1.0),
    ("a", [None, "a"], 0.5),
    ("a", ["b", None, None, None, "a"], 0.2),
    ("a", [None] * 5 + ["a"], 0.0),
])
def test_reciprocal_rank(target, candidates, score):
    assert reciprocal_rank_at_5(target, candidates) == score


def test_no_match_has_no_reciprocal_rank():
    assert reciprocal_rank_at_5(None, [None] * 5) == 0


def test_build_evaluate_and_stage(inputs, tmp_path):
    assert build(inputs) == 4
    assert pq.read_schema(inputs["output"]).equals(PREDICTIONS_SCHEMA)
    assert evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"]) == {
        "valid": {"n_labelled": 1, "n_matching": 1, "n_no_match": 0,
                  "mrr_at_5": 1.0, "mrr_at_5_matching_only": 1.0},
        "test": {"n_labelled": 2, "n_matching": 1, "n_no_match": 1,
                 "mrr_at_5": 0.25, "mrr_at_5_matching_only": 0.5},
    }
    destination = tmp_path / "dataset"
    stage_dataset(destination, *(inputs[key] for key in (
        "m1", "m2", "output", "splits", "labels",
    )), DEFAULT_CARD, shard_rows=2)
    card = (destination / "README.md").read_text(encoding="utf-8")
    configs = yaml.safe_load(card.split("---", 2)[1])["configs"]
    assert {config["config_name"] for config in configs} == SCHEMAS.keys()
    for config in configs:
        name = config["config_name"]
        pattern = config["data_files"][0]["path"]
        shards = sorted(destination.glob(pattern))
        assert shards
        for shard in shards:
            assert pq.read_schema(shard).equals(SCHEMAS[name])
            assert pq.ParquetFile(shard).metadata.num_rows <= 2
    papers = pq.read_table(destination / "data" / "papers")
    assert papers.num_rows == 4
    assert "venue_source" not in papers.column_names
    manifest = json.loads((destination / "package_manifest.json").read_text())
    assert manifest["evaluation"] == evaluation_report(inputs["output"], inputs["labels"], inputs["splits"])
    assert manifest["evaluation"]["inputs"]["labels_sha256"] in card
    reproduced = evaluation_report(destination / "data" / "predictions", inputs["labels"], inputs["splits"])
    assert reproduced["test"] == manifest["evaluation"]["test"]
    assert len(reproduced["inputs"]["prediction_shards_sha256"]) == 2


@pytest.mark.parametrize(("change", "error"), [
    ({"arxiv_id": "2410.99999"}, "unexpected keys"),
    ({"partition": "test"}, "wrong partition"),
    ({"partition": "other"}, "wrong partition"),
    ({"cand_1": "1706.00002"}, "outside its reference pool"),
    ({"groundtruth_arxiv_id": None}, "ground truth different from labels"),
])
def test_reject_invalid_predictions(inputs, change, error):
    build(inputs)
    rows = pq.read_table(inputs["output"]).to_pylist()
    rows[0].update(change)
    write_rows(inputs["output"], rows, PREDICTIONS_SCHEMA)
    with pytest.raises(ValueError, match=error):
        validate_predictions(*(inputs[key] for key in (
            "output", "splits", "bibtex", "references", "labels",
        )))


def test_model_output_excludes_unlabelled_entries_from_mrr(inputs, tmp_path):
    build(inputs)
    labels = pq.read_table(inputs["labels"])
    pq.write_table(labels.slice(0, labels.num_rows - 1), inputs["labels"])
    raw = tmp_path / "predictions_raw.parquet"
    final = pq.read_table(inputs["output"])
    pq.write_table(final.cast(pa.schema([(name, pa.string()) for name in final.column_names])), raw)
    assert build_predictions(*(inputs[key] for key in (
        "output", "splits", "bibtex", "references", "labels",
    )), raw, model_output=True) == 4
    assert pq.read_schema(inputs["output"]).equals(PREDICTIONS_SCHEMA)
    assert evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])["test"] == {
        "n_labelled": 1, "n_matching": 1, "n_no_match": 0,
        "mrr_at_5": 0.5, "mrr_at_5_matching_only": 0.5,
    }


def test_evaluation_rejects_wrong_split(inputs):
    build(inputs)
    rows = pq.read_table(inputs["output"]).to_pylist()
    rows[1]["partition"] = "test"
    write_rows(inputs["output"], rows, PREDICTIONS_SCHEMA)
    with pytest.raises(ValueError, match="wrong partition"):
        evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])


def test_evaluation_scores_partition_with_only_no_match_labels(inputs):
    labels = pq.read_table(inputs["labels"]).to_pylist()
    labels[2]["groundtruth_arxiv_id"] = None
    write_rows(inputs["labels"], labels)
    build(inputs)
    assert evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])["test"] == {
        "n_labelled": 2, "n_matching": 0, "n_no_match": 2,
        "mrr_at_5": 0.0, "mrr_at_5_matching_only": None,
    }


def test_pool_scores_are_weighted_by_all_labelled_entries(inputs):
    build(inputs)
    splits = pq.read_table(inputs["splits"]).to_pylist()
    for row in splits:
        row["label_pool"] = "manual" if row["partition"] == "test" else "auto"
    extra = {"arxiv_id": "2410.99999", "partition": "test", "label_pool": "auto"}
    write_rows(inputs["splits"], [*splits, extra])
    labels = pq.read_table(inputs["labels"]).to_pylist()
    predictions = pq.read_table(inputs["output"]).to_pylist()
    valid = next(row for row in predictions if row["partition"] == "valid")
    valid_label = next(row for row in labels if row["arxiv_id"] == valid["arxiv_id"])
    write_rows(inputs["labels"], [*labels, {**valid_label, "arxiv_id": extra["arxiv_id"]}])
    write_rows(inputs["output"], [
        *predictions, {**valid, "arxiv_id": extra["arxiv_id"], "partition": "test"},
    ], PREDICTIONS_SCHEMA)
    test = evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])["test"]
    assert test["n_labelled"] == 3
    assert test["mrr_at_5"] == 0.5
    assert test["mrr_at_5_matching_only"] == 0.75
    assert test["by_label_pool"]["manual"]["mrr_at_5"] == 0.25
    assert test["by_label_pool"]["auto"]["mrr_at_5"] == 1.0


def test_four_column_handoff_without_separate_split(inputs, tmp_path):
    partitions = {row["arxiv_id"]: row["partition"] for row in pq.read_table(inputs["splits"]).to_pylist()}
    labels = pq.read_table(inputs["labels"]).to_pylist()
    for row in labels:
        row["partition"] = partitions[row["arxiv_id"]]
    write_rows(inputs["labels"], labels)
    inputs["splits"] = None
    assert build(inputs) == 4
    assert evaluate_predictions(inputs["output"], inputs["labels"])["test"]["n_labelled"] == 2
    stage_dataset(tmp_path / "dataset", inputs["m1"], inputs["m2"], inputs["output"],
                  None, inputs["labels"], DEFAULT_CARD)
    labels[-1]["partition"] = "train"
    write_rows(inputs["labels"], labels)
    with pytest.raises(ValueError, match="conflicting partitions"):
        build(inputs)


@pytest.mark.parametrize("pool_size", [0, 1, 3, 5, 7])
def test_full_top_five_matches_pool_size(inputs, pool_size):
    rows = pq.read_table(inputs["references"]).to_pylist()
    paper = rows[0]["arxiv_id"]
    refs = [f"1706.{number:05d}" for number in range(100, 100 + pool_size)]
    write_rows(inputs["references"], rows[1:] + [
        {**rows[0], "ref_arxiv_id": ref} for ref in refs
    ], REFERENCE_SCHEMA)
    labels = pq.read_table(inputs["labels"]).to_pylist()
    labels[0]["groundtruth_arxiv_id"] = None
    write_rows(inputs["labels"], labels)
    rankings = pq.read_table(inputs["rankings"]).to_pylist()
    prefix = refs[:5]
    rankings[0].update(dict(zip(CANDIDATE_COLUMNS, prefix + [None] * (5 - len(prefix)))))
    write_rows(inputs["rankings"], rankings)
    assert build(inputs) == 4
    if prefix:
        rankings[0][CANDIDATE_COLUMNS[len(prefix) - 1]] = None
        write_rows(inputs["rankings"], rankings)
        with pytest.raises(ValueError, match="expected .* candidates"):
            build(inputs)


@pytest.mark.parametrize(("change", "error"), [
    ({"cand_1": None, "cand_3": "1706.00004"}, "null padding"),
    ({"cand_2": "1706.00004"}, "duplicate candidates"),
])
def test_rejects_invalid_candidate_positions(inputs, change, error):
    rows = pq.read_table(inputs["rankings"]).to_pylist()
    rows[2].update(change)
    write_rows(inputs["rankings"], rows)
    with pytest.raises(ValueError, match=error):
        build(inputs)


def test_stage_rejects_report_from_different_inputs(inputs, tmp_path):
    build(inputs)
    report = evaluation_report(inputs["output"], inputs["labels"], inputs["splits"])
    report["inputs"]["labels_sha256"] = "stale"
    report_path = tmp_path / "mrr_report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    destination = tmp_path / "dataset"
    with pytest.raises(ValueError, match="MRR report does not match"):
        stage_dataset(destination, inputs["m1"], inputs["m2"], inputs["output"],
                      inputs["splits"], inputs["labels"], DEFAULT_CARD, mrr_report=report_path)
    assert not destination.exists()


@pytest.mark.parametrize("table, error", [
    ("hierarchy", "hierarchy: integrity violation"),
    ("cross_publication", "hierarchy: integrity violation"),
    ("references", "references: integrity violation"),
    ("bibtex", "bibtex: integrity violation"),
    ("card", "Invalid Dataset Card"),
])
def test_invalid_package_is_not_staged(inputs, tmp_path, table, error):
    build(inputs)
    card = DEFAULT_CARD
    if table in {"hierarchy", "cross_publication"}:
        parent_id = "absent"
        if table == "cross_publication":
            path = inputs["m2"] / "elements.parquet"
            elements = pq.read_table(path).to_pylist()
            parent_id = "other_root"
            elements.append({"arxiv_id": "2410.00002", "element_id": parent_id, "kind": "document"})
            write_rows(path, elements, ELEMENTS_SCHEMA)
        write_rows(inputs["m2"] / "hierarchy.parquet", [
            {"arxiv_id": "2410.00001", "version": 1, "element_id": "id", "parent_id": parent_id},
        ], HIERARCHY_SCHEMA)
    elif table == "references":
        rows = pq.read_table(inputs["references"]).to_pylist()
        write_rows(inputs["references"], rows + rows[:1], REFERENCE_SCHEMA)
    elif table == "bibtex":
        rows = pq.read_table(inputs["bibtex"]).to_pylist()
        rows.append({**rows[0], "arxiv_id": "2410.00009"})
        write_rows(inputs["bibtex"], rows, BIBTEX_SCHEMA)
    else:
        card = tmp_path / "README.md"
        card.write_text(DEFAULT_CARD.read_text().replace("data/papers/", "data/paper/"))
    destination = tmp_path / "dataset"
    with pytest.raises(ValueError, match=error):
        stage_dataset(destination, *(inputs[key] for key in (
            "m1", "m2", "output", "splits", "labels",
        )), card)
    assert not destination.exists()


def test_upload_rejects_missing_shard_before_contacting_hub(inputs, tmp_path):
    build(inputs)
    destination = tmp_path / "dataset"
    stage_dataset(destination, *(inputs[key] for key in (
        "m1", "m2", "output", "splits", "labels",
    )), DEFAULT_CARD, shard_rows=2)
    (destination / "data" / "papers" / "part-00001.parquet").unlink()
    with pytest.raises(ValueError, match="validated manifest"):
        upload_dataset(destination, "owner/dataset")


def test_extract_member_uses_citing_publication_across_all_tables(inputs, tmp_path):
    build(inputs)
    group = tmp_path / "group"
    stage_dataset(group, *(inputs[key] for key in (
        "m1", "m2", "output", "splits", "labels",
    )), DEFAULT_CARD, shard_rows=1)
    test_paper = "2410.00003"
    member_papers = write_rows(tmp_path / "member_papers.parquet", [{"arxiv_id": test_paper}])
    member = tmp_path / "member"
    extract_member_dataset(group, member_papers, member)
    manifest = json.loads((member / "package_manifest.json").read_text())
    assert manifest["scope"]["evaluation_scope"] == "group"
    member_card = (member / "README.md").read_text(encoding="utf-8")
    assert "**1 citing publications**" in member_card
    assert f"`{test_paper}`" in member_card
    assert "No member-specific MRR is claimed" in member_card
    assert "| papers | 1 |" in member_card
    assert manifest["checksums"]["README.md"] == digest(member / "README.md")
    assert manifest["evaluation"] == evaluation_report(inputs["output"], inputs["labels"], inputs["splits"])
    for name, schema in SCHEMAS.items():
        source = pq.read_table(group / "data" / name)
        result = pq.read_table(member / "data" / name)
        assert result.schema.equals(schema)
        assert result.to_pylist() == [row for row in source.to_pylist() if row["arxiv_id"] == test_paper]
        assert manifest["row_counts"][name] == result.num_rows

    missing = write_rows(tmp_path / "missing.parquet", [{"arxiv_id": "2410.99998"}])
    with pytest.raises(ValueError, match="absent from the group package"):
        extract_member_dataset(group, missing, tmp_path / "missing")


def test_stage_cli_defaults_to_member_extraction(inputs, tmp_path, monkeypatch):
    from matching.upload_hf import main, _verified_package

    build(inputs)
    destination = tmp_path / "group-intermediate"
    monkeypatch.setattr("sys.argv", [
        "upload_hf", "stage", "--dev", "--dataset-dir", str(destination),
        "--m1-export", str(inputs["m1"]), "--m2-output", str(inputs["m2"]),
        "--predictions", str(inputs["output"]), "--labels", str(inputs["labels"]),
        "--splits", str(inputs["splits"]),
    ])
    main()
    _, manifest = _verified_package(destination)
    assert manifest["package_kind"] == "intermediate_group"
    assert "README.md" not in manifest["checksums"]
    assert not (destination / "README.md").exists()
    shard = next((destination / "data" / "predictions").glob("*.parquet"))
    shard.write_bytes(shard.read_bytes() + b"tampered")
    with pytest.raises((ValueError, OSError)):
        _verified_package(destination)


def test_intermediate_rejects_card_argument(inputs, tmp_path):
    with pytest.raises(ValueError, match="does not accept"):
        stage_dataset(tmp_path / "bad", inputs["m1"], inputs["m2"], inputs["output"],
                      inputs["splits"], inputs["labels"], DEFAULT_CARD, intermediate=True)


def test_real_model_output_round_trip(inputs, tmp_path):
    from matching.model import run

    partitions = {row["arxiv_id"]: row["partition"] for row in pq.read_table(inputs["splits"]).to_pylist()}
    labels = pq.read_table(inputs["labels"]).to_pylist()
    for row in labels:
        row["partition"] = partitions[row["arxiv_id"]]
    write_rows(inputs["labels"], labels)

    entries = pq.read_table(inputs["bibtex"]).to_pylist()
    entries.append({**entries[-1], "citation_key": "unlabelled"})
    write_rows(inputs["bibtex"], entries, BIBTEX_SCHEMA)
    references = pq.read_table(inputs["references"]).to_pylist()
    references.append({**references[0], "ref_arxiv_id": "1706.00005"})
    write_rows(inputs["references"], references, REFERENCE_SCHEMA)

    summary = run(
        bibtex_path=inputs["bibtex"], references_path=inputs["references"],
        elements_path=inputs["m2"] / "elements.parquet", groundtruth_path=inputs["labels"],
        splits_path=inputs["splits"],
        output_dir=tmp_path / "model",
    )
    assert summary["training_pairs"] == 2
    assert summary["positive_training_pairs"] == 1
    assert build_predictions(*(inputs[key] for key in (
        "output", "splits", "bibtex", "references", "labels",
    )), summary["outputs"]["predictions_raw"], model_output=True) == 5

    report = evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])
    rows = pq.read_table(inputs["output"]).to_pylist()
    test_match = next(row for row in rows if row["partition"] == "test" and row["citation_key"] == "shared")
    rank = [test_match[col] for col in CANDIDATE_COLUMNS].index(test_match["groundtruth_arxiv_id"]) + 1
    assert report == {
        "valid": {"n_labelled": 1, "n_matching": 1, "n_no_match": 0,
                  "mrr_at_5": 1.0, "mrr_at_5_matching_only": 1.0},
        "test": {"n_labelled": 2, "n_matching": 1, "n_no_match": 1,
                 "mrr_at_5": 1 / (2 * rank), "mrr_at_5_matching_only": 1 / rank},
    }

    destination = tmp_path / "dataset"
    stage_dataset(destination, *(inputs[key] for key in (
        "m1", "m2", "output", "splits", "labels",
    )), DEFAULT_CARD, shard_rows=2)
    source_dirs = {
        "papers": inputs["m1"], "references": inputs["m1"], "elements": inputs["m2"],
        "hierarchy": inputs["m2"], "bibtex": inputs["m2"], "predictions": tmp_path,
    }
    for name, schema in SCHEMAS.items():
        expected = pq.read_table(source_dirs[name] / f"{name}.parquet", columns=schema.names)
        actual = pq.read_table(destination / "data" / name)
        assert actual.schema.equals(schema)
        assert actual.to_pylist() == expected.to_pylist()


def test_release_round_trip_and_rejects_mismatched_inputs(inputs, tmp_path, monkeypatch):
    import matching.release as release
    import matching.upload_hf as upload
    from matching.model import run

    root = tmp_path / "release"
    handoff = root / "e1_handoff"
    handoff.mkdir(parents=True)
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(release, "CONFIG", config)
    split_rows = pq.read_table(inputs["splits"]).to_pylist()
    for row in split_rows:
        row["label_pool"] = "manual" if row["partition"] == "test" else "auto"
    splits = write_rows(handoff / "publication_split.parquet", split_rows)
    partitions = {row["arxiv_id"]: row["partition"] for row in split_rows}
    labels = write_rows(root / "groundtruth.parquet", [
        {**row, "partition": partitions[row["arxiv_id"]]}
        for row in pq.read_table(inputs["labels"]).to_pylist()
    ])
    refs = pq.read_table(inputs["references"])
    write_rows(inputs["references"], refs.to_pylist() + [
        {"arxiv_id": split_rows[0]["arxiv_id"], "ref_arxiv_id": "hep-th/9901001"},
    ], refs.schema)
    sources = {
        name: inputs[group] / f"{name}.parquet"
        for name, group in release.TABLE_GROUPS.items()
    }
    for name, group in release.TABLE_GROUPS.items():
        target = root / "corpus" / group / f"{name}.parquet"
        target.parent.mkdir(parents=True, exist_ok=True)
        release.snapshot(sources[name], target)
    pins = {name: {"rows": pq.ParquetFile(path).metadata.num_rows, "sha256": digest(path)}
            for name, path in sources.items()}
    e1_manifest = handoff / "manifest.json"
    e1_manifest.write_text(json.dumps({
        "input_artifacts": {name: pins[name] for name in ("papers", "references", "bibtex")},
        "artifact_checksums": {"groundtruth.parquet": digest(labels),
                               "e1_handoff/publication_split.parquet": digest(splits)},
    }))
    e1_hash = digest(e1_manifest)
    (handoff / "_SUCCESS").write_text(e1_hash)
    (config / "matching-e1-release.json").write_text(json.dumps({
        "release_id": "fixture", "handoff_manifest_sha256": e1_hash,
        "view_url": "https://example.test/release", "split": {"members": 1},
    }))
    (config / "matching-e3-corpus.json").write_text(json.dumps({
        "schema_version": 1, "e1_release": "fixture", "tables": pins,
        "member_m2_sha256": {"fixture": {f"M2/{name}": "0" * 64 for name in
                                        ("manifest.json", "bibtex.parquet", "elements.parquet",
                                         "hierarchy.parquet")}},
    }))

    group_ids = pq.read_table(sources["papers"], columns=["arxiv_id"])["arxiv_id"].to_pylist()
    ids_hash = release.publication_ids_digest(group_ids)
    (config / "matching-e3-package.json").write_text(json.dumps({
        "schema_version": 1, "e1_manifest_sha256": e1_hash,
        "labels_sha256": digest(labels), "split_sha256": digest(splits),
        "group_publication_ids_sha256": ids_hash,
        "members": {"fixture": {"publication_count": len(group_ids), "publication_ids_sha256": ids_hash,
                                "papers_sha256": digest(sources["papers"])}},
    }))

    train_args = dict(bibtex_path=inputs["bibtex"], references_path=inputs["references"],
                      groundtruth_path=labels, splits_path=splits, output_dir=tmp_path / "training",
                      release_root=root)
    with pytest.raises(FileNotFoundError):
        run(**train_args, elements_path=tmp_path / "missing.parquet")
    outputs = run(**train_args, elements_path=sources["elements"])["outputs"]
    raw = Path(outputs["predictions_raw"])
    args = (inputs["output"], splits, inputs["bibtex"], inputs["references"], labels, raw)
    original_raw = raw.read_bytes()
    raw.write_bytes(original_raw + b"unexpected")
    with pytest.raises(ValueError, match="checksum differs"):
        build_predictions(*args, model_output=True, release_root=root)
    raw.write_bytes(original_raw)
    assert build_predictions(*args, model_output=True, release_root=root) == 4

    report = evaluation_report(inputs["output"], labels, splits)
    assert report["test"]["by_label_pool"]["manual"]["n_no_match"] == 1
    assert report["test"]["by_label_pool"]["manual"]["mrr_at_5"] == report["test"]["mrr_at_5"]
    assert report["test"]["by_label_pool"]["auto"] == {
        "n_labelled": 0, "n_matching": 0, "n_no_match": 0,
        "mrr_at_5": None, "mrr_at_5_matching_only": None,
    }
    from matching.metrics import main as metrics_main

    report_path = tmp_path / "official-report.json"
    monkeypatch.setattr("sys.argv", [
        "metrics", "--release-root", str(root), "--out", str(report_path),
        "--predictions", str(inputs["output"]), "--labels", str(labels), "--splits", str(splits),
        "--bibtex", str(inputs["bibtex"]), "--references", str(inputs["references"]),
    ])
    metrics_main()
    assert json.loads(report_path.read_text()) == report
    stage_args = (inputs["m1"], inputs["m2"], inputs["output"], splits, labels, DEFAULT_CARD)
    papers = inputs["m1"] / "papers.parquet"
    original_papers = papers.read_bytes()
    pq.write_table(pq.read_table(papers).slice(0, 3), papers)
    destination = tmp_path / "official"
    with pytest.raises(ValueError, match="Release corpus mismatch: papers"):
        stage_dataset(destination, *stage_args, release_root=root)
    assert not destination.exists()
    papers.write_bytes(original_papers)
    elements = inputs["m2"] / "elements.parquet"
    original_elements = elements.read_bytes()
    write_rows(elements, [{"element_id": "different", "arxiv_id": split_rows[0]["arxiv_id"],
                           "kind": "document"}], ELEMENTS_SCHEMA)
    with pytest.raises(ValueError, match="Release corpus mismatch: elements"):
        stage_dataset(destination, *stage_args, release_root=root)
    elements.write_bytes(original_elements)
    final_receipt = release.receipt_path(inputs["output"])
    receipt = release.read_json(final_receipt)
    release.write_receipt(final_receipt, {**receipt, "predictions_sha256": "0" * 64})
    with pytest.raises(ValueError, match="receipt does not match"):
        stage_dataset(destination, *stage_args, release_root=root)
    release.write_receipt(final_receipt, receipt)
    stage_dataset(destination, *stage_args, release_root=root, mrr_report=report_path)
    manifest = json.loads((destination / "package_manifest.json").read_text())
    assert manifest["mode"] == "release"
    assert manifest["prediction_receipt"]["training"]["predictions_raw_sha256"] == digest(raw)
    assert manifest["evaluation"] == report
    intermediate_dir = tmp_path / "intermediate-group"
    stage_dataset(intermediate_dir, *stage_args[:-1], release_root=root,
                  mrr_report=report_path)
    assert not (intermediate_dir / "README.md").exists()
    with pytest.raises(ValueError, match="Extract a member package"):
        upload_dataset(intermediate_dir, "fixture/intermediate")
    intermediate_member = tmp_path / "from-intermediate"
    extract_member_dataset(intermediate_dir, papers, intermediate_member, member="fixture")
    extracted = release.read_json(intermediate_member / "package_manifest.json")
    assert "package_kind" not in extracted
    assert extracted["checksums"]["README.md"] == digest(intermediate_member / "README.md")
    assert extracted["evaluation"] == report
    assert "No member-specific MRR is claimed" in (intermediate_member / "README.md").read_text()
    member = tmp_path / "member"
    wrong_papers = write_rows(tmp_path / "wrong.parquet", [{"arxiv_id": group_ids[0]}])
    with pytest.raises(ValueError, match="approved assignment"):
        extract_member_dataset(destination, wrong_papers, member, member="fixture")
    write_rows(wrong_papers, [{"arxiv_id": paper} for paper in group_ids])
    with pytest.raises(ValueError, match="approved assignment"):
        extract_member_dataset(destination, wrong_papers, member, member="fixture")
    with pytest.raises(ValueError, match="approved assignment"):
        extract_member_dataset(destination, papers, member, member="unknown")
    extract_member_dataset(destination, papers, member, member="fixture")
    child = release.read_json(member / "package_manifest.json")
    assert child["scope"]["group_manifest_sha256"] == digest(destination / "package_manifest.json")
    assert child["row_counts"] == manifest["row_counts"]
    with pytest.raises(ValueError, match="requires a group package"):
        extract_member_dataset(member, papers, tmp_path / "nested", member="fixture")

    uploaded = []
    monkeypatch.setattr(upload, "_upload_verified", lambda directory, repo, manifest: uploaded.append(manifest))
    upload_dataset(destination, "fixture/group")
    trusted = digest(member / "package_manifest.json")
    upload_dataset(member, "fixture/member", manifest_sha256=trusted)
    assert uploaded == [manifest, child]
    # Equivalent JSON still has different bytes from the approved artifact.
    with (member / "package_manifest.json").open("a") as handle:
        handle.write("\n")
    with pytest.raises(ValueError, match="independently recorded"):
        upload_dataset(member, "fixture/member", manifest_sha256=trusted)
    for key, value in (
        ("release", {}),
        ("prediction_receipt", {}),
        ("row_counts", {**manifest["row_counts"], "papers": 1}),
        ("scope", {"kind": "member"}),
        ("evaluation", {**report, "valid": {**report["valid"], "mrr_at_5": 0.0}}),
    ):
        release.write_receipt(destination / "package_manifest.json", {**manifest, key: value})
        with pytest.raises(ValueError):
            upload_dataset(destination, "fixture/invalid")
    assert uploaded == [manifest, child]


def test_development_package_cannot_be_relabelled_for_upload(inputs, tmp_path, monkeypatch):
    import matching.upload_hf as upload

    build(inputs)
    group = tmp_path / "group"
    stage_dataset(group, *(inputs[key] for key in
                  ("m1", "m2", "output", "splits", "labels")), DEFAULT_CARD)
    path = group / "package_manifest.json"
    manifest = json.loads(path.read_text())
    path.write_text(json.dumps({**manifest, "mode": "release"}))
    monkeypatch.setattr(upload, "_upload_verified", lambda *args: pytest.fail("upload was invoked"))
    with pytest.raises(ValueError, match="approved release pins"):
        upload_dataset(group, "fixture/dev")


def test_extraction_reads_only_verified_snapshot(inputs, tmp_path, monkeypatch):
    import matching.upload_hf as upload

    build(inputs)
    group = tmp_path / "group"
    stage_dataset(group, *(inputs[key] for key in
                  ("m1", "m2", "output", "splits", "labels")), DEFAULT_CARD)
    member_papers = write_rows(tmp_path / "member.parquet", [{"arxiv_id": "2410.00003"}])
    member_hash = digest(member_papers)
    verify = upload._verified_package
    source_shard = next((group / "data/predictions").glob("*.parquet"))
    source_card = group / "README.md"

    def mutate_originals(snapshot):
        result = verify(snapshot)
        table = pq.read_table(source_shard)
        rows = table.to_pylist()
        row = next(row for row in rows if row["partition"] == "test" and row["groundtruth_arxiv_id"])
        row["cand_1"], row["cand_2"] = row["cand_2"], row["cand_1"]
        write_rows(source_shard, rows, table.schema)
        source_card.write_text("changed original card")
        write_rows(member_papers, [{"arxiv_id": "2410.00001"}])
        return result

    monkeypatch.setattr(upload, "_verified_package", mutate_originals)
    destination = tmp_path / "member"
    extract_member_dataset(group, member_papers, destination)
    _, manifest = verify(destination)
    assert manifest["scope"]["member_papers_sha256"] == member_hash
    rows = pq.read_table(destination / "data/predictions").to_pylist()
    assert all(row["arxiv_id"] == "2410.00003" for row in rows)
    matched = next(row for row in rows if row["groundtruth_arxiv_id"])
    assert matched["cand_2"] == matched["groundtruth_arxiv_id"]
    with pytest.raises(ValueError, match="Dataset Card"):
        extract_member_dataset(group, member_papers, tmp_path / "corrupt")
    assert not (tmp_path / "corrupt").exists()


def test_metrics_cli_rejects_invalid_top_five(inputs, tmp_path, monkeypatch):
    from matching.metrics import main

    build(inputs)
    rows = pq.read_table(inputs["output"]).to_pylist()
    row = next(row for row in rows if row["partition"] == "test")
    row["cand_1"] = None
    write_rows(inputs["output"], rows, PREDICTIONS_SCHEMA)
    report = tmp_path / "report.json"
    monkeypatch.setattr("sys.argv", [
        "metrics", "--dev", "--out", str(report),
        *[item for name in ("splits", "labels", "bibtex", "references")
          for item in (f"--{name}", str(inputs[name]))],
        "--predictions", str(inputs["output"]),
    ])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert not report.exists()


@pytest.mark.parametrize("invalid", ["not-an-arxiv-id", "1706.00001v2", " 1706.00001"])
def test_stage_rejects_invalid_references_outside_split(inputs, tmp_path, invalid):
    build(inputs)
    refs = pq.read_table(inputs["references"])
    write_rows(inputs["references"], refs.to_pylist() + [
        {"arxiv_id": "2410.99999", "ref_arxiv_id": invalid},
    ], refs.schema)
    destination = tmp_path / "dataset"
    with pytest.raises(ValueError, match="2410.99999.*invalid arXiv ID"):
        stage_dataset(destination, *(inputs[key] for key in
                      ("m1", "m2", "output", "splits", "labels")), DEFAULT_CARD)
    assert not destination.exists()


def test_stage_uses_snapshot_when_predictions_change(inputs, tmp_path, monkeypatch):
    import matching.upload_hf as upload

    build(inputs)
    before = evaluation_report(inputs["output"], inputs["labels"], inputs["splits"])
    write_shards = upload._write_shards
    rows = pq.read_table(inputs["output"]).to_pylist()
    match = next(row for row in rows if row["partition"] == "test" and row["groundtruth_arxiv_id"])
    match["cand_1"], match["cand_2"] = match["cand_2"], match["cand_1"]

    def mutate_source(source, *args):
        if source.name == "predictions.parquet":
            write_rows(inputs["output"], rows, PREDICTIONS_SCHEMA)
        return write_shards(source, *args)

    monkeypatch.setattr(upload, "_write_shards", mutate_source)
    destination = tmp_path / "dataset"
    stage_dataset(destination, *(inputs[key] for key in
                  ("m1", "m2", "output", "splits", "labels")), DEFAULT_CARD)
    staged = evaluation_report(destination / "data/predictions", inputs["labels"], inputs["splits"])
    assert staged["test"] == before["test"]
    assert evaluation_report(inputs["output"], inputs["labels"], inputs["splits"])["test"] != before["test"]
    assert json.loads((destination / "package_manifest.json").read_text())["evaluation"] == before
