import hashlib
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from matching.groundtruth import GROUNDTRUTH_SCHEMA
from matching.groundtruth import verify_handoff


def pin(root):
    manifest = root / 'e1_handoff/manifest.json'
    data = json.loads(manifest.read_text())
    data['artifact_checksums'] = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob('*') if p.is_file() and p.name not in ('manifest.json', '_SUCCESS')}
    manifest.write_text(json.dumps(data))
    (manifest.parent / '_SUCCESS').write_text(hashlib.sha256(manifest.read_bytes()).hexdigest())


def delivery(tmp_path):
    support = tmp_path / 'e1_handoff'
    (support / 'manual').mkdir(parents=True)
    rows = [dict(arxiv_id=pub, citation_key='k', groundtruth_arxiv_id=None, partition=part)
            for pub, part in [('manual1', 'valid'), ('auto1', 'valid'),
                              ('manual2', 'test'), ('auto2', 'test')]]
    pq.write_table(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA), tmp_path / 'groundtruth.parquet')
    pq.write_table(pa.Table.from_pylist([dict(arxiv_id=r['arxiv_id'], partition=r['partition'],
        label_pool='manual' if r['arxiv_id'].startswith('manual') else 'auto',
        labeled_entries=1, bibtex_entries=1) for r in rows]), support / 'publication_split.parquet')
    pq.write_table(pa.Table.from_pylist([{k: v for k, v in r.items() if k != 'partition'}
        for r in rows if r['arxiv_id'].startswith('manual')]), support / 'manual/original.parquet')
    (support / 'manifest.json').write_text(json.dumps(dict(members=1, groundtruth_rows=4,
                                                         partition_entries=dict(valid=2, test=2))))
    pin(tmp_path)
    return tmp_path


def test_portable_handoff_and_checksum_failure(tmp_path):
    root = delivery(tmp_path)
    report = verify_handoff(root)
    assert report['groundtruth_rows'] == 4 and report['manual_rows'] == 2
    (root / 'groundtruth.parquet').write_bytes(b'changed')
    with pytest.raises(ValueError, match='Checksum mismatch'):
        verify_handoff(root)


def test_changed_manual_decision_is_rejected_even_with_updated_receipt(tmp_path):
    root = delivery(tmp_path)
    path = root / 'e1_handoff/manual/original.parquet'
    rows = pq.read_table(path).to_pylist()
    rows[0]['groundtruth_arxiv_id'] = 'different'
    pq.write_table(pa.Table.from_pylist(rows), path)
    pin(root)
    with pytest.raises(ValueError, match='Manual decisions changed'):
        verify_handoff(root)


def test_groundtruth_cannot_cross_its_publication_partition(tmp_path):
    root = delivery(tmp_path)
    path = root / 'groundtruth.parquet'
    rows = pq.read_table(path).to_pylist()
    rows[0]['partition'] = 'train'
    pq.write_table(pa.Table.from_pylist(rows, schema=GROUNDTRUTH_SCHEMA), path)
    pin(root)
    with pytest.raises(ValueError, match='assigned partition'):
        verify_handoff(root)


@pytest.mark.parametrize('module,commands', [
    ('candidate_pool', []), ('auto_matcher', []), ('labeling', []),
    ('labeling', ['plan']), ('groundtruth', []), ('groundtruth', ['group']),
    ('groundtruth', ['verify-handoff']), ('group_tools', ['inputs']),
    ('group_tools', ['freeze']),
])
def test_consolidated_cli_entrypoints_are_available(module, commands):
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / 'src'), PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-m', 'matching.' + module, *commands, '--help'],
                            cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout.lower()
