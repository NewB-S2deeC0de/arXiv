"""Pinned inputs and provenance for the official matching release."""

import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import pyarrow.parquet as pq

from crawler.storage import digest

CONFIG = Path(__file__).resolve().parents[2] / "config"
TABLE_GROUPS = dict(papers="m1", references="m1", bibtex="m2",
                    elements="m2", hierarchy="m2")
TRAINING_SOURCE_FILES = ("model.py", "features.py", "validate_predictions.py", "release.py")


def read_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def publication_ids_digest(ids):
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()


def is_hex_digest(value, length=64):
    return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)


def package_release_pins():
    locator = read_json(CONFIG / "matching-e1-release.json")
    corpus_path = CONFIG / "matching-e3-corpus.json"
    corpus = read_json(corpus_path)
    package = read_json(CONFIG / "matching-e3-package.json")
    members = package["members"]
    if (package["schema_version"] != 1
            or package["e1_manifest_sha256"] != locator["handoff_manifest_sha256"]
            or corpus["e1_release"] != locator["release_id"]
            or members.keys() != corpus["member_m2_sha256"].keys()
            or sum(pin["publication_count"] for pin in members.values()) != corpus["tables"]["papers"]["rows"]):
        raise ValueError("Package assignment pins differ from the approved release")
    release = {
        "e1_release": locator["release_id"],
        "e1_url": locator["view_url"],
        "e1_manifest_sha256": package["e1_manifest_sha256"],
        "corpus_manifest_sha256": digest(corpus_path),
        "inputs_sha256": {**{name: corpus["tables"][name]["sha256"] for name in TABLE_GROUPS},
                          "labels": package["labels_sha256"], "splits": package["split_sha256"]},
    }
    return release, corpus["tables"], package


def snapshot(path, destination):
    """Copy an input into private scratch space before hashing or reading it."""
    path = Path(path)
    if path.is_dir():
        shutil.copytree(path, destination)
    else:
        shutil.copyfile(path, destination)
    return destination


def verify_release(root, **inputs):
    """Check all five corpus tables and both E1 artifacts against tracked pins."""
    root = Path(root)
    locator = read_json(CONFIG / "matching-e1-release.json")
    corpus = read_json(CONFIG / "matching-e3-corpus.json")
    handoff = root / "e1_handoff"
    manifest_hash = locator["handoff_manifest_sha256"]
    if ((handoff / "_SUCCESS").read_text(encoding="ascii").strip() != manifest_hash
            or digest(handoff / "manifest.json") != manifest_hash):
        raise ValueError("E1 handoff differs from the pinned release")
    manifest = read_json(handoff / "manifest.json")
    members = corpus["member_m2_sha256"]
    required = {"M2/manifest.json", "M2/bibtex.parquet", "M2/elements.parquet", "M2/hierarchy.parquet"}
    if (corpus["schema_version"] != 1 or corpus["e1_release"] != locator["release_id"]
            or len(members) != locator["split"]["members"]
            or any(required != pins.keys() for pins in members.values())):
        raise ValueError("Missing pinned M2 member provenance for this E1 release")
    hashes = {}
    for name, group in TABLE_GROUPS.items():
        path = inputs.get(name, root / "corpus" / group / f"{name}.parquet")
        pin = corpus["tables"][name]
        if name in ("papers", "references", "bibtex"):
            frozen = manifest["input_artifacts"][name]
            if any(pin[field] != frozen[field] for field in ("sha256", "rows")):
                raise ValueError(f"Corpus manifest differs from E1 for {name}")
        hashes[name] = digest(path)
        if hashes[name] != pin["sha256"] or pq.ParquetFile(path).metadata.num_rows != pin["rows"]:
            raise ValueError(f"Release corpus mismatch: {name}")
    for name, relative in (("labels", "groundtruth.parquet"),
                           ("splits", "e1_handoff/publication_split.parquet")):
        path = inputs.get(name, root / relative)
        if path is None:
            raise ValueError(f"Release requires an explicit {name} path")
        hashes[name] = digest(path)
        if hashes[name] != manifest["artifact_checksums"][relative]:
            raise ValueError(f"E1 release checksum mismatch: {name}")
    return {
        "e1_release": locator["release_id"],
        "e1_url": locator["view_url"],
        "e1_manifest_sha256": manifest_hash,
        "corpus_manifest_sha256": digest(CONFIG / "matching-e3-corpus.json"),
        "inputs_sha256": hashes,
    }


def receipt_path(output):
    return Path(output).with_suffix(".receipt.json")


def write_receipt(path, receipt):
    path = Path(path)
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)


def verify_training(receipt, release):
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("status") != "complete" or receipt.get("release") != release
            or not is_hex_digest(receipt.get("predictions_raw_sha256"))
            or not is_hex_digest(receipt.get("model_sha256"))
            or not is_hex_digest(receipt.get("code_commit"), 40)
            or not isinstance(receipt.get("implementation_sha256"), dict)
            or receipt["implementation_sha256"].keys() != {
                f"src/matching/{name}" for name in TRAINING_SOURCE_FILES
            }
            or not all(is_hex_digest(value) for value in receipt["implementation_sha256"].values())):
        raise ValueError("Training receipt does not match the verified release")


def verify_prediction_lineage(receipt, release):
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("status") != "complete" or not is_hex_digest(receipt.get("predictions_sha256"))):
        raise ValueError("Prediction receipt does not match the final predictions")
    verify_training(receipt.get("training"), release)


def verify_prediction_receipt(receipt, predictions, release):
    verify_prediction_lineage(receipt, release)
    if receipt["predictions_sha256"] != digest(predictions):
        raise ValueError("Prediction receipt does not match the final predictions")
    return receipt


def add_run_mode(parser, *, required=True):
    mode = parser.add_mutually_exclusive_group(required=required)
    mode.add_argument("--release-root", type=Path, help="Root of the pinned E1 handoff and group corpus")
    mode.add_argument("--dev", action="store_true", help="Run on development inputs")
