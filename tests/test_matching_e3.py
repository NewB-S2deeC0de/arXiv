import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from crawler.export import PAPER_SCHEMA, REFERENCE_SCHEMA
from matching.metrics import evaluate_predictions, reciprocal_rank_at_5
from matching.upload_hf import DEFAULT_CARD, SCHEMAS, stage_dataset, upload_dataset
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
            [None] * 5,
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
    (None, [None] * 5, 0.0),
])
def test_reciprocal_rank(target, candidates, score):
    assert reciprocal_rank_at_5(target, candidates) == score


def test_build_evaluate_and_stage(inputs, tmp_path):
    assert build(inputs) == 4
    assert pq.read_schema(inputs["output"]).equals(PREDICTIONS_SCHEMA)
    assert evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"]) == {
        "valid": {"n_queries": 1, "mrr_at_5": 1.0},
        "test": {"n_queries": 2, "mrr_at_5": 0.25},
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
        "n_queries": 1, "mrr_at_5": 0.5,
    }


def test_evaluation_rejects_wrong_split(inputs):
    build(inputs)
    rows = pq.read_table(inputs["output"]).to_pylist()
    rows[1]["partition"] = "test"
    write_rows(inputs["output"], rows, PREDICTIONS_SCHEMA)
    with pytest.raises(ValueError, match="wrong partition"):
        evaluate_predictions(inputs["output"], inputs["labels"], inputs["splits"])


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
        "valid": {"n_queries": 1, "mrr_at_5": 1.0},
        "test": {"n_queries": 2, "mrr_at_5": 1 / (2 * rank)},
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
