from fractions import Fraction
import pytest
from m2_report.common import COUNTERS,coverage
from supplemental_report.common import ReportError,Inputs,sha
from supplemental_report.m2_coverage import aggregate,combine,reconcile
from m2_report.metrics import histogram
from test_supplemental_fixtures import csv_file


def rows():
    result={}
    for i,(total,parsed) in enumerate([(0,0),(1,1),(3,1),(2,0)]):
        row={k:0 for k in COUNTERS};row.update(versions_total=total,versions_parsed=parsed,versions_empty=total-parsed,seconds=2024.12345)
        result[f'2501.{i+1:05d}']=row
    return result


def test_paired_macro_micro_zero_and_joint():
    r=aggregate(rows());assert r['categories']=={'full':1,'partial':1,'none':1,'zero_denominator':1}
    assert r['macro_parsed_fraction']=={'numerator':4,'denominator':9,'value':4/9}
    assert r['micro_parsed_fraction']=={'numerator':1,'denominator':3,'value':1/3}
    assert sum(f for t,p,f in r['joint_histogram'])==r['processed']==4
    assert r['paper_seconds']['mean']==2024.12345


def test_twenty_thousand_and_weighted_quantile():
    values=rows();expanded={f'synthetic-{i}':list(values.values())[i%4] for i in range(20_000)}
    r=aggregate(expanded);assert r['processed']==20_000 and r['paper_seconds']['n']==20_000
    assert histogram({1:1,3:2,5:1})['quantiles']['0.5']==3
    assert aggregate({})['macro_parsed_fraction'] is None


@pytest.mark.parametrize('mutation',['duplicate','missing','extra','negative','bool','nan','partition','pending','gather'])
def test_strict_coverage_adapter(tmp_path,mutation):
    values=rows();records=[{'arxiv_id':p,**r} for p,r in values.items()];expected=set(values)
    if mutation=='duplicate':records.append(records[0])
    if mutation=='missing':records.pop()
    if mutation=='extra':records[0]['arxiv_id']='2501.99999'
    if mutation=='negative':records[0]['versions_total']=-1
    if mutation=='bool':records[0]['versions_total']=True
    if mutation=='nan':records[0]['seconds']='NaN'
    if mutation=='partition':records[0]['versions_total']=1
    if mutation=='pending':records[0].update(versions_total=1,versions_pending=1)
    if mutation=='gather':records[0]['gather_failed']=1
    path=tmp_path/'coverage.csv';csv_file(path,['arxiv_id',*COUNTERS,'seconds'],records)
    with pytest.raises(ReportError):coverage(path,expected)


def test_group_joint_and_marginals_are_exact_sums():
    a=aggregate(rows());b=aggregate(rows());all_rows={**rows(),**{'copy-'+k:v for k,v in rows().items()}}
    expected=aggregate(all_rows);summary={'coverage':{'assigned_papers':8,'processed_papers':8,'counters':expected['counters']}}
    combined=combine([a,b],summary,{'paper_seconds':expected['paper_seconds']})
    assert combined['joint_histogram']==expected['joint_histogram']
    assert combined['observed_versions']==expected['observed_versions'] and combined['parsed_versions']==expected['parsed_versions']
    assert combined['macro_parsed_fraction']==expected['macro_parsed_fraction']
