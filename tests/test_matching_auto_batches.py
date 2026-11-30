import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from matching.auto_matcher import run_batched_auto
from matching.auto_matcher import write_auto_labels
from matching.candidate_pool import build_candidate_pool


def test_second_process_cannot_touch_output_while_writer_lock_held(tmp_path):
    import subprocess
    import sys
    from matching.auto_matcher import _run_lock
    b, r = inputs(tmp_path)
    out = tmp_path / 'run'
    with _run_lock(out):
        code = ('from matching.auto_matcher import run_batched_auto; '
                f'run_batched_auto({str(b)!r}, {str(r)!r}, {str(out)!r}, resume=True)')
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        assert result.returncode != 0 and 'Auto writer lock exists' in result.stderr
        assert not out.exists()


def test_worker_snapshot_drift_is_persisted_before_initializer_failure(tmp_path):
    import hashlib
    from matching.auto_matcher import _initialize, InputDriftError
    folder = tmp_path / 'run/_inputs'
    folder.mkdir(parents=True)
    b, r = inputs(folder)
    checksums = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (b, r)}
    original = r.read_bytes()
    pq.write_table(pq.read_table(r).slice(0, 1), r)
    with pytest.raises(InputDriftError):
        _initialize(str(b), str(r), None, checksums)
    r.write_bytes(original)
    assert (folder.parent / 'invalidated.json').is_file()


def test_mid_run_input_change_never_publishes_success(tmp_path):
    b, r = inputs(tmp_path)
    original = r.read_bytes()
    out = tmp_path / 'run'
    def mutate(message):
        if message == 'All batches completed; merging outputs.':
            pq.write_table(pq.read_table(r).slice(0, 1), r)
    with pytest.raises(ValueError, match='Input checksum changed during auto run'):
        run_batched_auto(b, r, out, batch_publications=1, log=mutate)
    assert not (out / '_SUCCESS').exists()
    assert not out.with_name(out.name + '.writer.lock').exists()
    assert (out / 'invalidated.json').is_file()
    r.write_bytes(original)
    with pytest.raises(ValueError, match='invalidated'):
        run_batched_auto(b, r, out, batch_publications=1, resume=True, log=lambda _: None)


@pytest.mark.parametrize('mutation', ['empty', 'labels', 'evidence', 'summary', 'queue',
                                     'checksum', 'publications', 'run_fingerprint'])
def test_resume_rejects_published_batch_with_incomplete_or_changed_receipt(tmp_path, mutation):
    b, r = inputs(tmp_path)
    out = tmp_path / 'run'
    run_batched_auto(b, r, out, batch_publications=3, log=lambda _: None)
    (out / '_SUCCESS').unlink()
    batch = out / '_batches/00000'
    path = batch / 'batch_receipt.json'
    receipt = json.loads(path.read_text())
    if mutation == 'empty':
        receipt['checksums'] = {}
    elif mutation in ('labels', 'evidence', 'summary'):
        name = {'labels': 'auto_labels.parquet', 'evidence': 'pair_evidence.parquet', 'summary': 'summary.json'}[mutation]
        receipt['checksums'].pop(name)
    elif mutation == 'queue':
        (batch / 'review_queue.parquet').unlink()
    elif mutation == 'checksum':
        receipt['checksums']['auto_labels.parquet'] = '0' * 64
    elif mutation == 'publications':
        receipt['publications'] = ['wrong']
    else:
        receipt['run_fingerprint'] = 'wrong'
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='Corrupt finished batch'):
        run_batched_auto(b, r, out, batch_publications=3, resume=True, log=lambda _: None)
    assert not (out / '_SUCCESS').exists()


@pytest.mark.parametrize('restore_before_finish', [True, False])
def test_workers_read_pinned_A_snapshot_even_when_source_changes_B_then_back_A(tmp_path, monkeypatch, restore_before_finish):
    import matching.auto_matcher as matcher
    b, r = inputs(tmp_path)
    original = r.read_bytes()
    output = tmp_path / 'run'
    executor_type = matcher.ProcessPoolExecutor
    class ChangeSourceBeforeWorkerRead:
        def __init__(self, **kwargs):
            # Config and copy A already exist. B would cause a different match.
            changed = pq.read_table(r).to_pylist()
            changed[0]['ref_title'] = 'Entirely different subject'
            pq.write_table(pa.Table.from_pylist(changed), r)
            self.executor = executor_type(**kwargs)
        def __enter__(self):
            return self.executor.__enter__()
        def __exit__(self, *args):
            try:
                return self.executor.__exit__(*args)
            finally:
                if restore_before_finish:
                    r.write_bytes(original)
    monkeypatch.setattr(matcher, 'ProcessPoolExecutor', ChangeSourceBeforeWorkerRead)
    if not restore_before_finish:
        with pytest.raises(ValueError, match='Input checksum changed during auto run'):
            run_batched_auto(b, r, output, batch_publications=3, log=lambda _: None)
        assert (output / 'invalidated.json').is_file() and not (output / '_SUCCESS').exists()
        r.write_bytes(original)
        with pytest.raises(ValueError, match='invalidated'):
            run_batched_auto(b, r, output, batch_publications=3, resume=True, log=lambda _: None)
        return
    report = run_batched_auto(b, r, output, batch_publications=3, log=lambda _: None)
    direct = tmp_path / 'direct'
    expected = write_auto_labels(build_candidate_pool(b, r), direct)
    assert report['counts'] == expected['counts']
    assert pq.read_table(output / 'auto_labels.parquet').equals(pq.read_table(direct / 'auto_labels.parquet'))
    config = json.loads((output / 'run_config.json').read_text())
    assert (output / '_inputs/1.parquet').read_bytes() == original
    receipt = json.loads((output / '_batches/00000/batch_receipt.json').read_text())
    assert receipt['run_fingerprint']
    assert config['schema_version'] == 3
    assert 'matching/candidate_pool.py' in config['implementation_checksums']


def test_dependency_only_edit_blocks_resume_without_reusing_completed_batch(tmp_path, monkeypatch):
    import matching.auto_matcher as matcher
    b, r = inputs(tmp_path)
    paths = matcher._implementation_paths()
    dependency = tmp_path / 'candidate_pool.py'
    dependency.write_bytes(paths['matching/candidate_pool.py'].read_bytes())
    paths['matching/candidate_pool.py'] = dependency
    monkeypatch.setattr(matcher, '_implementation_paths', lambda: paths)
    out = tmp_path / 'run'
    run_batched_auto(b, r, out, batch_publications=3, log=lambda _: None)
    (out / '_SUCCESS').unlink()
    batch = out / '_batches/00000/auto_labels.parquet'
    before = batch.read_bytes(), batch.stat().st_mtime_ns
    with dependency.open('ab') as handle:
        handle.write(b'\n# dependency-only edit\n')
    with pytest.raises(ValueError, match='implementation.*changed'):
        run_batched_auto(b, r, out, batch_publications=3, resume=True, log=lambda _: None)
    assert before == (batch.read_bytes(), batch.stat().st_mtime_ns)
    assert not (out / '_SUCCESS').exists()


def test_legacy_implementation_receipt_is_explicit_read_only_verification(tmp_path):
    import hashlib
    from matching.auto_matcher import verify_implementation
    archive = tmp_path / 'archive'
    archive.mkdir()
    matcher = archive / 'auto_matcher.py'
    matcher.write_bytes(b'# original archived matcher\n')
    before = matcher.read_bytes()
    config = dict(schema_version=2, matcher_implementation_sha256=hashlib.sha256(before).hexdigest())
    with pytest.raises(ValueError, match='Legacy run lacks dependency receipts'):
        verify_implementation(config)
    assert verify_implementation(config, archive_root=archive, allow_legacy=True) == 'legacy_matcher_only'
    assert matcher.read_bytes() == before
    with pytest.raises(ValueError, match='Unsupported run receipt schema'):
        verify_implementation(dict(config, schema_version=4), archive_root=archive, allow_legacy=True)


def test_interrupted_merge_resumes_completed_batches_and_preserves_foreign_temp(tmp_path):
    b, r = inputs(tmp_path)
    out = tmp_path / 'interrupted'
    def interrupt(message):
        if message == 'All batches completed; merging outputs.':
            raise KeyboardInterrupt('Synthetic interruption')
    with pytest.raises(KeyboardInterrupt):
        run_batched_auto(b, r, out, batch_publications=1, log=interrupt)
    stamps = {p: p.stat().st_mtime_ns for p in (out / '_batches').rglob('auto_labels.parquet')}
    orphan = out / '_batches/00000.working-previous-session'
    orphan.mkdir()
    (orphan / 'evidence.txt').write_text('Preserve interrupted forensic data')
    resumed = run_batched_auto(b, r, out, batch_publications=1, resume=True, log=lambda _: None)
    clean = tmp_path / 'clean'
    expected = run_batched_auto(b, r, clean, batch_publications=1, log=lambda _: None)
    assert resumed['counts'] == expected['counts']
    assert all(p.stat().st_mtime_ns == stamp for p, stamp in stamps.items())
    assert (orphan / 'evidence.txt').read_text() == 'Preserve interrupted forensic data'
    for name in ('auto_labels', 'pair_evidence', 'review_queue'):
        assert pq.read_table(out / f'{name}.parquet').equals(pq.read_table(clean / f'{name}.parquet'))


def inputs(tmp_path):
    bib = pa.Table.from_pylist([
        dict(arxiv_id='p1', citation_key='a', title='A matching title', authors=['Smith, A']),
        dict(arxiv_id='p2', citation_key='b', title='Other matching title', authors=['Jones, B']),
        dict(arxiv_id='p3', citation_key='c', title='No corresponding work', authors=['Chan, C']),
    ])
    refs = pa.Table.from_pylist([
        dict(arxiv_id='p1', ref_arxiv_id='r1', ref_title='A matching title', ref_authors=['A Smith']),
        dict(arxiv_id='p2', ref_arxiv_id='r2', ref_title='Other matching title', ref_authors=['B Jones']),
        dict(arxiv_id='p2', ref_arxiv_id='r3', ref_title='Other matching title', ref_authors=['B Jones']),
    ])
    b=tmp_path/'bib.parquet';r=tmp_path/'refs.parquet'
    pq.write_table(bib,b);pq.write_table(refs,r)
    return b,r


def ordered(rows, key):
    return sorted(rows,key=lambda r:tuple(r[k] for k in key))


def test_batch_predictions_evidence_and_fingerprint_equal_original_matcher(tmp_path):
    b,r=inputs(tmp_path)
    direct=tmp_path/'direct';batched=tmp_path/'batched'
    original=write_auto_labels(build_candidate_pool(b,r),direct)
    report=run_batched_auto(b,r,batched,batch_publications=1,workers=2,log=lambda _:None)
    assert report['counts']==original['counts']
    assert report['candidate_pool_sha256']==original['candidate_pool_sha256']
    for name,keys in [('auto_labels',['arxiv_id','citation_key']),
                      ('pair_evidence',['arxiv_id','citation_key','ref_arxiv_id'])]:
        assert ordered(pq.read_table(batched/f'{name}.parquet').to_pylist(),keys)==ordered(
            pq.read_table(direct/f'{name}.parquet').to_pylist(),keys)
    queue=pq.read_table(batched/'review_queue.parquet').to_pylist()
    assert len(queue)==1 and queue[0]['arxiv_id']=='p2'
    assert (batched/'_SUCCESS').is_file()
    with pytest.raises(FileExistsError):
        run_batched_auto(b,r,batched,batch_publications=1)


def test_resume_reuses_finished_batches_and_rejects_changed_inputs(tmp_path):
    b,r=inputs(tmp_path);out=tmp_path/'run'
    report=run_batched_auto(b,r,out,batch_publications=2,workers=1,log=lambda _:None)
    parts={p:p.stat().st_mtime_ns for p in (out/'_batches').rglob('auto_labels.parquet')}
    (out/'_SUCCESS').unlink()
    resumed=run_batched_auto(b,r,out,batch_publications=2,workers=1,resume=True,log=lambda _:None)
    assert resumed['counts']==report['counts']
    assert all(p.stat().st_mtime_ns==stamp for p,stamp in parts.items())
    assert run_batched_auto(b,r,out,batch_publications=2,resume=True,log=lambda _:None)['counts']==report['counts']
    with pytest.raises(ValueError,match='changed'):
        run_batched_auto(b,r,out,batch_publications=1,resume=True,log=lambda _:None)
    pq.write_table(pq.read_table(r).slice(0,1),r)
    with pytest.raises(ValueError,match='changed'):
        run_batched_auto(b,r,out,batch_publications=2,resume=True,log=lambda _:None)


def test_explicit_exclusion_and_corrupt_completed_output(tmp_path):
    b,r=inputs(tmp_path);out=tmp_path/'run'
    report=run_batched_auto(b,r,out,batch_publications=1,excluded_publications=['p1'],log=lambda _:None)
    assert report['publications']==['p2','p3']
    path=out/'auto_labels.parquet'
    path.write_bytes(b'corrupted')
    with pytest.raises(ValueError,match='checksum mismatch'):
        run_batched_auto(b,r,out,batch_publications=1,excluded_publications=['p1'],resume=True,log=lambda _:None)
def test_batch_snapshot_matches_direct_canonical_pool_with_duplicate_and_null_references(tmp_path):
    b,r=inputs(tmp_path)
    refs=pq.read_table(r)
    null=pa.Table.from_pylist([dict(arxiv_id='p1',ref_arxiv_id=None,ref_title='ignored',ref_authors=[])],schema=refs.schema)
    pq.write_table(pa.concat_tables([refs,refs,null]),r)
    bib=pq.read_table(b);pq.write_table(pa.concat_tables([bib,bib]),b)
    direct=write_auto_labels(build_candidate_pool(b,r),tmp_path/'direct')
    batch=run_batched_auto(b,r,tmp_path/'batched',batch_publications=2,workers=1,log=lambda _:None)
    assert direct['candidate_pool_sha256']==batch['candidate_pool_sha256']
    assert direct['counts']==batch['counts']


def test_conflicting_batch_input_fails_before_spawning_any_batch(tmp_path):
    b,r=inputs(tmp_path);refs=pq.read_table(r);extra=refs.slice(0,1).to_pylist()[0];extra['ref_title']='conflicting'
    pq.write_table(pa.concat_tables([refs,pa.Table.from_pylist([extra],schema=refs.schema)]),r)
    output=tmp_path/'batched'
    with pytest.raises(ValueError,match='Conflicting rows'):
        run_batched_auto(b,r,output,batch_publications=1,workers=2,log=lambda _:None)
    assert not (output/'_batches').exists()
