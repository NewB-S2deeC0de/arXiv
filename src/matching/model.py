"""LightGBM training and Top-5 inference for reference matching (issue E2).

The module is deliberately self-contained: it consumes the E1 ground truth and
the M1/M2 published tables, trains on ``partition == 'train'`` and writes a
publication-scoped ``predictions_raw.parquet`` together with the model and the
feature-importance report.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
from importlib.metadata import version
from itertools import groupby
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .features import (
    FEATURE_NAMES,
    CitationIndex,
    TfidfTitleIndex,
    _SENTENCE_KINDS,
    _first_text,
    _reference_title,
    collect_titles,
    extract_features,
    text_of,
)
from .validate_predictions import read_matching_scope
from .release import add_run_mode, digest, snapshot, verify_release, write_receipt

PARTITIONS = ('train', 'valid', 'test')
CANDIDATE_COLUMNS = tuple(f'cand_{index}' for index in range(1, 6))
PREDICTION_COLUMNS = (
    'arxiv_id',
    'partition',
    'citation_key',
    'groundtruth_arxiv_id',
    *CANDIDATE_COLUMNS,
)
PREDICTION_SCHEMA = pa.schema(
    [pa.field(name, pa.string(), nullable=True) for name in PREDICTION_COLUMNS]
)

_GROUNDTRUTH_COLUMNS = ('arxiv_id', 'citation_key', 'groundtruth_arxiv_id', 'partition')
_PAIR_COLUMNS = ('arxiv_id', 'citation_key', 'ref_arxiv_id')


def _read_parquet(path: str | Path) -> pd.DataFrame:
    return pq.read_table(str(path)).to_pandas()


def _require_columns(frame: pd.DataFrame, columns: Sequence[str], label: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f'{label} is missing columns: {", ".join(missing)}')


def _string_or_none(value: Any) -> str | None:
    text = text_of(value)
    return text or None


def discover_reference_path(root: str | Path) -> Path:
    """Find the most recently written valid ``references.parquet`` under ``root``."""

    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f'reference search root does not exist: {root}')
    root_parts = [part.lower() for part in root.parts]
    if any(part.startswith(('staging-', 'staging_'))
           or part in ('staging', 'staging_exports', '.staging_exports') for part in root_parts):
        raise FileNotFoundError(f'no valid references.parquet with manifest found under {root}')
    candidates = []
    for path in sorted(root.rglob('references.parquet')):
        try:
            rel = path.relative_to(root)
        except ValueError:
            rel = path
        if any(part.startswith('.') or part.lower().startswith(('staging-', 'staging_'))
               or part.lower() in ('staging', 'staging_exports') for part in rel.parts):
            continue
        manifest_file = path.parent / 'manifest.json'
        if not manifest_file.is_file():
            continue
        try:
            manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
            if not isinstance(manifest, dict) or manifest.get('schema_version') != 3:
                continue
            expected = manifest.get('checksums', {}).get('references.parquet')
            if not isinstance(expected, str) or len(expected) != 64:
                continue
            int(expected, 16)
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected.lower():
                continue
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        candidates.append(path)
    if not candidates:
        raise FileNotFoundError(f'no valid references.parquet with manifest found under {root}')
    return max(candidates, key=lambda path: (path.stat().st_mtime, str(path)))


def resolve_input_path(value: str | Path | None, default: str | Path) -> Path:
    """Resolve an optional CLI path, allowing a directory for references."""

    path = Path(value) if value is not None else Path(default)
    for candidate in (path.absolute(), path.resolve()):
        if any(part.lower().startswith(('staging-', 'staging_')) or part.lower() in
               ('staging', 'staging_exports', '.staging_exports') for part in candidate.parts):
            raise ValueError(f'staging input is not published: {path}')
    if path.is_dir():
        return discover_reference_path(path)
    if not path.exists():
        raise FileNotFoundError(f'input file does not exist: {path}')
    # A Parquet file inside a published snapshot is not a standalone input.
    if path.name == 'references.parquet' and ((path.parent / 'manifest.json').exists()
            or 'exports' in path.parts or 'exports' in path.resolve().parts):
        found = discover_reference_path(path.parent)
        if found != path:
            raise ValueError(f'invalid snapshot input: {path}')
    return path


def build_candidate_pairs(
    bibtex: pd.DataFrame,
    references: pd.DataFrame,
    arxiv_ids: set[str],
) -> tuple[list[tuple[str, str, str]], dict[tuple[str, str], Mapping[str, Any]], dict[tuple[str, str], Mapping[str, Any]]]:
    """Build the deterministic publication-scoped Cartesian candidate space."""

    _require_columns(bibtex, ('arxiv_id', 'citation_key'), 'bibtex')
    _require_columns(references, ('arxiv_id', 'ref_arxiv_id'), 'references')

    bib_selected = bibtex[bibtex['arxiv_id'].map(text_of).isin(arxiv_ids)].copy()
    ref_selected = references[references['arxiv_id'].map(text_of).isin(arxiv_ids)].copy()
    bib_selected['arxiv_id'] = bib_selected['arxiv_id'].map(text_of)
    bib_selected['citation_key'] = bib_selected['citation_key'].map(text_of)
    ref_selected['arxiv_id'] = ref_selected['arxiv_id'].map(text_of)
    ref_selected['ref_arxiv_id'] = ref_selected['ref_arxiv_id'].map(text_of)

    bib_selected = bib_selected.drop_duplicates(subset=['arxiv_id', 'citation_key'], keep='first')
    ref_selected = ref_selected[
        ref_selected['ref_arxiv_id'].ne('') & ref_selected['ref_arxiv_id'].notna()
    ].drop_duplicates(subset=['arxiv_id', 'ref_arxiv_id'], keep='first')

    bib_index: dict[tuple[str, str], Mapping[str, Any]] = {
        (row['arxiv_id'], row['citation_key']): row
        for row in bib_selected.sort_values(['arxiv_id', 'citation_key']).to_dict('records')
    }
    ref_index: dict[tuple[str, str], Mapping[str, Any]] = {
        (row['arxiv_id'], row['ref_arxiv_id']): row
        for row in ref_selected.sort_values(['arxiv_id', 'ref_arxiv_id']).to_dict('records')
    }
    refs_by_publication: dict[str, list[str]] = defaultdict(list)
    for arxiv_id, ref_id in sorted(ref_index):
        refs_by_publication[arxiv_id].append(ref_id)

    pairs = [
        (arxiv_id, citation_key, ref_id)
        for arxiv_id, citation_key in sorted(bib_index)
        for ref_id in refs_by_publication.get(arxiv_id, ())
    ]
    return pairs, bib_index, ref_index


def build_feature_frame(
    pairs: Sequence[tuple[str, str, str]],
    bib_index: Mapping[tuple[str, str], Mapping[str, Any]],
    ref_index: Mapping[tuple[str, str], Mapping[str, Any]],
    bibtex: pd.DataFrame,
    references: pd.DataFrame,
    elements: pd.DataFrame,
    *,
    train_publications: set[str],
) -> tuple[pd.DataFrame, TfidfTitleIndex, CitationIndex]:
    """Compute the six E2 features for every candidate pair."""

    train_bibtex = bibtex.loc[bibtex['arxiv_id'].map(text_of).isin(train_publications)]
    train_references = references.loc[references['arxiv_id'].map(text_of).isin(train_publications)]
    titles = TfidfTitleIndex().fit(collect_titles(train_bibtex, train_references))
    citations = CitationIndex.from_elements(elements)
    identifiers = np.empty((len(pairs), len(_PAIR_COLUMNS)), dtype=object)
    values = np.empty((len(pairs), len(FEATURE_NAMES)), dtype=np.float64)
    offset = 0
    for arxiv_id, group in groupby(pairs, key=lambda pair: pair[0]):
        rows = list(group)
        bib_keys = dict.fromkeys(key for _, key, _ in rows)
        ref_ids = dict.fromkeys(ref_id for _, _, ref_id in rows)
        bib_positions = {key: index for index, key in enumerate(bib_keys)}
        ref_positions = {ref_id: index for index, ref_id in enumerate(ref_ids)}
        cosine = titles.similarities(
            [_first_text(bib_index[(arxiv_id, key)], ('title',)) for key in bib_positions],
            [_reference_title(ref_index[(arxiv_id, ref_id)]) for ref_id in ref_positions],
        )
        for index, pair in enumerate(rows, start=offset):
            _, key, ref_id = pair
            features = extract_features(
                bib_index[(arxiv_id, key)], ref_index[(arxiv_id, ref_id)],
                titles=titles, citations=citations,
                title_similarity=float(cosine[bib_positions[key], ref_positions[ref_id]]),
            )
            identifiers[index] = pair
            values[index] = tuple(features.values())
        offset += len(rows)
    frame = pd.DataFrame({
        **{name: identifiers[:, idx] for idx, name in enumerate(_PAIR_COLUMNS)},
        **{name: values[:, idx] for idx, name in enumerate(FEATURE_NAMES)},
    }, copy=False)
    return frame, titles, citations


def training_labels(
    pairs: Sequence[tuple[str, str, str]],
    groundtruth: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    """Return a train-only pair mask and its binary labels."""

    truth: dict[tuple[str, str], str | None] = {
        (row.arxiv_id, row.citation_key): _string_or_none(row.groundtruth_arxiv_id)
        for row in groundtruth.loc[groundtruth['partition'].eq('train')].itertuples(index=False)
    }
    mask = np.array([(arxiv_id, citation_key) in truth for arxiv_id, citation_key, _ in pairs])
    labels = np.array(
        [
            1 if truth.get((arxiv_id, citation_key)) == ref_id else 0
            for arxiv_id, citation_key, ref_id in pairs
        ],
        dtype=np.int8,
    )
    return mask, labels


def train_model(features: pd.DataFrame, labels: np.ndarray) -> Any:
    """Fit the requested LightGBM binary classifier."""

    from lightgbm import LGBMClassifier

    model = LGBMClassifier(
        n_estimators=150,
        max_depth=5,
        learning_rate=0.05,
        random_state=42,
        n_jobs=1,
        verbosity=-1,
    )
    model.fit(features[list(FEATURE_NAMES)], labels)
    return model


def rank_predictions(
    pairs: pd.DataFrame,
    probabilities: np.ndarray,
    bib_index: Mapping[tuple[str, str], Mapping[str, Any]],
    groundtruth: pd.DataFrame,
    partitions: Mapping[str, str],
) -> pd.DataFrame:
    """Select the five highest-probability candidates per BibTeX entry."""

    scored = pairs[list(_PAIR_COLUMNS)].copy()
    scored['score'] = np.asarray(probabilities, dtype=float)
    scored = scored.sort_values(
        ['arxiv_id', 'citation_key', 'score', 'ref_arxiv_id'],
        ascending=[True, True, False, True],
        kind='mergesort',
    ).reset_index(drop=True)
    scored['rank'] = scored.groupby(['arxiv_id', 'citation_key'], sort=False).cumcount() + 1
    top = scored[scored['rank'] <= len(CANDIDATE_COLUMNS)]
    wide = top.pivot(index=['arxiv_id', 'citation_key'], columns='rank', values='ref_arxiv_id')

    truth: dict[tuple[str, str], str | None] = {
        (row.arxiv_id, row.citation_key): _string_or_none(row.groundtruth_arxiv_id)
        for row in groundtruth.itertuples(index=False)
    }
    base = [
        {
            'arxiv_id': arxiv_id,
            'citation_key': citation_key,
            'partition': partitions[arxiv_id],
            'groundtruth_arxiv_id': truth.get((arxiv_id, citation_key)),
        }
        for arxiv_id, citation_key in bib_index
        if arxiv_id in partitions
    ]
    predictions = pd.DataFrame(base)
    if predictions.empty:
        return pd.DataFrame(columns=list(PREDICTION_COLUMNS))

    predictions = predictions.merge(
        wide.reset_index().rename(columns={rank: CANDIDATE_COLUMNS[rank - 1] for rank in wide.columns}),
        on=['arxiv_id', 'citation_key'],
        how='left',
    ).reindex(columns=PREDICTION_COLUMNS)
    partition_order = {name: index for index, name in enumerate(PARTITIONS)}
    predictions['_order'] = predictions['partition'].map(partition_order).fillna(len(PARTITIONS))
    predictions = predictions.sort_values(
        ['_order', 'arxiv_id', 'citation_key'], kind='mergesort'
    ).drop(columns='_order')
    for column in PREDICTION_COLUMNS:
        predictions[column] = predictions[column].map(_string_or_none)
    return predictions[list(PREDICTION_COLUMNS)].reset_index(drop=True)


def feature_importance_frame(model: Any) -> pd.DataFrame:
    """Tabulate split and gain importances for all six features."""

    gains = list(model.booster_.feature_importance(importance_type='gain'))
    splits = list(model.feature_importances_)
    frame = pd.DataFrame(
        {
            'feature': list(FEATURE_NAMES[: len(splits)]),
            'split': splits,
            'gain': gains[: len(splits)],
        }
    )
    return frame.sort_values(['gain', 'split'], ascending=False).reset_index(drop=True)


def write_outputs(
    output_dir: str | Path,
    model: Any,
    importances: pd.DataFrame,
    predictions: pd.DataFrame,
    scored: pd.DataFrame,
) -> dict[str, str]:
    """Persist predictions, scores, checkpoint and the importance report."""

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    prediction_path = output_dir / 'predictions_raw.parquet'
    table = pa.Table.from_pandas(predictions, schema=PREDICTION_SCHEMA, preserve_index=False)
    pq.write_table(table, str(prediction_path))

    score_path = output_dir / 'candidate_scores.parquet'
    pq.write_table(pa.Table.from_pandas(scored, preserve_index=False), str(score_path))

    model_path = output_dir / 'lgbm_model.txt'
    model.booster_.save_model(str(model_path))

    importance_path = output_dir / 'feature_importances.csv'
    importances.to_csv(importance_path, index=False)

    chart_path: str | None = None
    try:
        import matplotlib

        matplotlib.use('Agg')
        import matplotlib.pyplot as plt

        figure, axis = plt.subplots(figsize=(8, 4))
        ordered = importances.sort_values('gain')
        axis.barh(ordered['feature'], ordered['gain'], color='#4c78a8')
        axis.set_xlabel('LightGBM gain')
        axis.set_title('Feature importances (gain)')
        figure.tight_layout()
        png_path = output_dir / 'feature_importances.png'
        figure.savefig(png_path, dpi=150)
        plt.close(figure)
        chart_path = str(png_path)
    except ImportError:
        pass

    outputs = {
        'predictions_raw': str(prediction_path),
        'candidate_scores': str(score_path),
        'model': str(model_path),
        'feature_importances': str(importance_path),
    }
    if chart_path is not None:
        outputs['feature_importances_chart'] = chart_path
    return outputs


def run(
    *,
    bibtex_path: str | Path,
    references_path: str | Path,
    elements_path: str | Path,
    groundtruth_path: str | Path,
    output_dir: str | Path,
    splits_path: str | Path | None = None,
    release_root: Path | None = None,
) -> dict[str, Any]:
    if release_root is None:
        summary = _train_and_rank(bibtex_path=bibtex_path, references_path=references_path,
                                  elements_path=elements_path, groundtruth_path=groundtruth_path,
                                  output_dir=output_dir, splits_path=splits_path)
        summary.pop("model_parameters")
        return summary
    if splits_path is None:
        raise ValueError("Release training requires --splits")
    destination = Path(output_dir).resolve()
    if destination.exists():
        raise ValueError(f"Choose a new release training directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as directory:
        work = Path(directory)
        inputs = {
            name: snapshot(path, work / f"{name}.parquet")
            for name, path in dict(bibtex=bibtex_path, references=references_path,
                                   elements=elements_path, labels=groundtruth_path, splits=splits_path).items()
        }
        release = verify_release(release_root, **inputs)
        repo = Path(__file__).resolve().parents[2]
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
        ).strip()
        implementation = {
            f"src/matching/{name}": digest(Path(__file__).with_name(name))
            for name in ("model.py", "features.py", "validate_predictions.py", "release.py")
        }
        staged = work / "outputs"
        summary = _train_and_rank(
            bibtex_path=inputs["bibtex"], references_path=inputs["references"],
            elements_path=inputs["elements"], groundtruth_path=inputs["labels"],
            splits_path=inputs["splits"], output_dir=staged,
        )
        receipt = {
            "schema_version": 1, "status": "complete", "release": release, "code_commit": commit,
            "implementation_sha256": implementation,
            "features": list(FEATURE_NAMES), "model_parameters": summary.pop("model_parameters"),
            "versions": {name: version(name) for name in ("lightgbm", "numpy", "pandas", "pyarrow",
                                                          "scikit-learn")},
            "counts": {name: summary[name] for name in ("pairs_total", "training_pairs",
                                                       "positive_training_pairs", "predictions", "partitions")},
            "predictions_raw_sha256": digest(staged / "predictions_raw.parquet"),
            "model_sha256": digest(staged / "lgbm_model.txt"),
        }
        write_receipt(staged / "training_manifest.json", receipt)
        staged.rename(destination)
        summary["outputs"] = {
            key: str(destination / Path(path).name) if path is not None else None
            for key, path in summary["outputs"].items()
        }
        summary["outputs"]["training_manifest"] = str(destination / "training_manifest.json")
        return summary


def _train_and_rank(
    *,
    bibtex_path: str | Path,
    references_path: str | Path,
    elements_path: str | Path,
    groundtruth_path: str | Path,
    output_dir: str | Path,
    splits_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the full train-and-rank pipeline and return a JSON-safe summary."""

    partitions, labelled = read_matching_scope(splits_path, groundtruth_path)
    groundtruth = pd.DataFrame.from_records(
        ({**row, 'partition': partitions[paper]} for (paper, _), row in labelled.items()),
        columns=_GROUNDTRUTH_COLUMNS,
    )
    del labelled
    bibtex = _read_parquet(bibtex_path)
    references = _read_parquet(references_path)
    pairs, bib_index, ref_index = build_candidate_pairs(
        bibtex, references, set(partitions)
    )
    missing = partitions.keys() - {paper for paper, _ in bib_index}
    if missing:
        raise ValueError(f'Split publications absent from BibTeX: {sorted(missing)[:3]!r}')
    for row in groundtruth.itertuples(index=False):
        key = (row.arxiv_id, row.citation_key)
        if key not in bib_index:
            raise ValueError(f'groundtruth: {key!r} is absent from BibTeX')
        target = _string_or_none(row.groundtruth_arxiv_id)
        if target is not None and (row.arxiv_id, target) not in ref_index:
            raise ValueError(f'groundtruth: {key!r} target {target!r} is outside its reference pool')
    train_mask, labels = training_labels(pairs, groundtruth)
    if not train_mask.any():
        raise ValueError('groundtruth produced no training pairs')
    elements = pd.DataFrame()
    if Path(elements_path).exists():
        elements = pq.read_table(
            elements_path,
            columns=['arxiv_id', 'kind', 'content'],
            filters=[('arxiv_id', 'in', list(partitions)), ('kind', 'in', sorted(_SENTENCE_KINDS))],
        ).to_pandas()
    features, titles, citations = build_feature_frame(
        pairs, bib_index, ref_index, bibtex, references, elements,
        train_publications={paper for paper, partition in partitions.items() if partition == 'train'},
    )
    pair_count = len(pairs)
    del pairs, titles, citations, elements, bibtex, references, ref_index
    model = train_model(features.loc[train_mask].reset_index(drop=True), labels[train_mask])

    probabilities = model.predict_proba(features[list(FEATURE_NAMES)])[:, 1]
    predictions = rank_predictions(features, probabilities, bib_index, groundtruth, partitions)
    features['score'] = probabilities
    importances = feature_importance_frame(model)
    outputs = write_outputs(output_dir, model, importances, predictions, features)

    return {
        'pairs_total': pair_count,
        'training_pairs': int(train_mask.sum()),
        'positive_training_pairs': int(labels[train_mask].sum()),
        'predictions': len(predictions),
        'partitions': {
            partition: int(predictions['partition'].eq(partition).sum())
            for partition in PARTITIONS
        },
        'outputs': outputs,
        'model_parameters': model.get_params(),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bibtex', default='runtime/parsed/bibtex.parquet')
    parser.add_argument(
        '--references',
        default=None,
        help='references.parquet path, or a directory to search recursively',
    )
    parser.add_argument('--elements', default='runtime/parsed/elements.parquet')
    parser.add_argument('--groundtruth', default='runtime/matching/groundtruth.parquet')
    parser.add_argument('--splits', type=Path, help='Cross-check the E1 publication split before training')
    parser.add_argument('--output-dir', default='runtime/matching')
    parser.add_argument('--quiet', action='store_true')
    add_run_mode(parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.release_root is not None and (args.references is None or not Path(args.references).is_file()):
        parser.error("Release training requires --references to name the merged Parquet file")
    references_path = resolve_input_path(args.references, 'runtime/exports')
    summary = run(
        bibtex_path=Path(args.bibtex),
        references_path=references_path,
        elements_path=Path(args.elements),
        groundtruth_path=Path(args.groundtruth),
        output_dir=Path(args.output_dir),
        splits_path=args.splits,
        release_root=args.release_root,
    )
    if not args.quiet:
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
