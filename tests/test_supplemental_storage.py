from pathlib import Path
import os
import stat
import tracemalloc
from types import SimpleNamespace
import pytest
from supplemental_report.storage import scan_tree,Budgets,classify


def scan(root,**kw):return scan_tree(root,{'2501.00001'},config_hash='x',progress=lambda x:None,**kw)


def test_stat_only_sparse_and_disjoint(tmp_path,monkeypatch):
    root=tmp_path/'root';(root/'parsed/_parts').mkdir(parents=True);(root/'data/2501.00001/versions/v1/source/tex').mkdir(parents=True)
    (root/'data/2501.00001/versions/v1/source/tex/a.tex').write_text('tex')
    (root/'parsed/_parts/x').write_bytes(b'abc')
    audit=root/'parsed/bibtex_audit.json'
    with audit.open('wb') as f:f.truncate(15_000_000_000)
    original=Path.open
    def guard(self,*a,**k):
        if self.is_relative_to(root):pytest.fail('corpus payload opened')
        return original(self,*a,**k)
    monkeypatch.setattr(Path,'open',guard)
    result=scan(root,scratch_parent=tmp_path)
    assert result['complete_logical_bytes']==15_000_000_006
    assert result['categories']['m2_parts']['complete_logical_bytes']==3
    assert result['assigned_folders_present']==1
    assert sum(c['complete_logical_bytes'] for c in result['categories'].values())==result['complete_logical_bytes']
    assert result['unique_physical_bytes'] is None


def test_budget_partial_and_absence(tmp_path):
    root=tmp_path/'root';root.mkdir();(root/'a').write_text('a');(root/'b').write_text('b')
    result=scan(root,budgets=Budgets(max_files=1),scratch_parent=tmp_path)
    assert result['state']=='partial' and result['complete_logical_bytes'] is None and result['observed_bytes_lower_bound']==1
    assert scan(tmp_path/'missing')['state']=='not_present'
    empty=tmp_path/'empty';empty.mkdir();assert scan(empty)['complete_logical_bytes']==0


def test_symlink_not_followed(tmp_path):
    root=tmp_path/'root';root.mkdir();(root/'loop').symlink_to(root,target_is_directory=True)
    result=scan(root);assert result['state']=='partial' and result['errors']['nested_symlink']==1


def test_permission_and_vanished_are_partial(tmp_path,monkeypatch):
    root=tmp_path/'root';(root/'denied').mkdir(parents=True);(root/'file').write_text('x')
    real=os.scandir
    def denied(path):
        if not isinstance(path,int) and Path(path).name=='denied':raise PermissionError('denied')
        return real(path)
    monkeypatch.setattr(os,'scandir',denied)
    result=scan(root);assert result['state']=='partial' and result['errors']['PermissionError']==1
    assert result['complete_logical_bytes'] is None


def test_generator_bounded_memory(tmp_path,monkeypatch):
    root=tmp_path/'root';root.mkdir()
    sample=SimpleNamespace(st_mode=stat.S_IFREG|0o644,st_dev=100,st_ino=1,st_size=1,st_mtime_ns=0,st_nlink=1)
    class Entry:
        def __init__(self,n):self.name=f'file-{n}';self.path=str(root/self.name)
        def stat(self,follow_symlinks=False):return sample
    class Entries:
        def __init__(self):self.rows=iter(range(100_000))
        def __iter__(self):return self
        def __next__(self):return Entry(next(self.rows))
        def close(self):pass
    real=os.scandir
    monkeypatch.setattr(os,'scandir',lambda p:Entries() if not isinstance(p,int) and Path(p)==root else real(p))
    real_stat=Path.stat
    monkeypatch.setattr(Path,'stat',lambda p,*a,**k:sample if p.parent==root and p.name.startswith('file-') else real_stat(p,*a,**k))
    tracemalloc.start();result=scan(root,budgets=Budgets(max_entries_per_dir=100_001));_,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
    assert result['counts']['files']==100_000 and result['state']=='complete'
    assert peak<8*1024**2


def test_layout_ambiguous_is_other():
    assert classify(('data','2501.00001','a.tex'))==('canonical_corpus','other')
    assert classify(('data','2501.00001','versions','v1','source','tex','a.bib'))==('canonical_corpus','retained_bib')
    assert classify(('data','2501.00001','a.tex'),True)[0]=='recovery_corpus'


def test_vanished_entry_and_mutation(tmp_path,monkeypatch):
    root=tmp_path/'root';root.mkdir();real=os.scandir
    class Gone:
        name='vanished';path=str(root/'vanished')
        def stat(self,follow_symlinks=False):raise FileNotFoundError('gone')
    class Entries:
        def __init__(self):self.iterator=iter([Gone()])
        def __iter__(self):return self
        def __next__(self):return next(self.iterator)
        def close(self):pass
    monkeypatch.setattr(os,'scandir',lambda p:Entries() if not isinstance(p,int) and Path(p)==root else real(p))
    result=scan(root);assert result['state']=='partial' and result['errors']['FileNotFoundError']==1


def test_directory_mutation_detected(tmp_path,monkeypatch):
    root=tmp_path/'root';root.mkdir();real=os.scandir
    class Entries:
        def __iter__(self):return self
        def __next__(self):raise StopIteration
        def close(self):(root/'concurrent-new-file').write_text('changed')
    monkeypatch.setattr(os,'scandir',lambda p:Entries() if not isinstance(p,int) and Path(p)==root else real(p))
    result=scan(root);assert result['state']=='partial' and result['errors']['directory_changed']==1


def test_missing_parts_and_audit_explicit(tmp_path):
    root=tmp_path/'root';root.mkdir()
    result=scan(root)
    assert result['direct_parsed_status']['_parts']['state']=='not_present'
    assert result['direct_parsed_status']['bibtex_audit.json']['state']=='not_present'


def test_uncached_file_mutation_detected(tmp_path,monkeypatch):
    root=tmp_path/'root';root.mkdir();p=root/'file';p.write_text('x');original=p.stat();real=Path.stat
    changed=SimpleNamespace(st_mode=original.st_mode,st_size=original.st_size,st_mtime_ns=original.st_mtime_ns+1,st_dev=original.st_dev,st_ino=original.st_ino)
    monkeypatch.setattr(Path,'stat',lambda path,*a,**k:changed if path==p else real(path,*a,**k))
    result=scan(root);assert result['state']=='partial' and result['errors']['file_changed']==1


@pytest.mark.parametrize('kwargs',[{'max_depth':0},{'max_files':True},{'max_seconds':float('nan')},{'scratch_bytes':-1}])
def test_budget_values_fail_closed(kwargs):
    from supplemental_report.common import ReportError
    with pytest.raises(ReportError):Budgets(**kwargs)


def test_frozen_declared_group_totals_separate_from_current():
    from supplemental_report.common import load_pins
    from supplemental_report.storage import historical_storage_summary
    result=historical_storage_summary(load_pins()['historical_storage'])
    assert result['m2_group_declared']['declared_output_bytes']==59_068_234_240
    assert result['m2_group_declared']['declared_parts_bytes']==59_177_259_876
    assert result['m1_final_data_logical_bytes'] is None and result['m2_full_final_tree_bytes'] is None


def test_missing_historical_declaration_is_unknown_not_zero():
    from supplemental_report.storage import historical_storage_summary
    assert historical_storage_summary({})['m2_group_declared']['declared_output_bytes'] is None
