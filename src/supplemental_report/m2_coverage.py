"""Paired publication counts, directly bound to the frozen coverage bytes."""
from collections import Counter
from fractions import Fraction
from m2_report.common import coverage, COUNTERS
from m2_report.metrics import histogram
from .common import close, need


def aggregate(rows):
    joint=Counter();totals=Counter();categories=Counter({'full':0,'partial':0,'none':0,'zero_denominator':0})
    ratios=Fraction(0);eligible=0;times=Counter()
    for row in rows.values():
        total,parsed=row['versions_total'],row['versions_parsed']
        joint[total,parsed]+=1;totals.update({k:row[k] for k in COUNTERS});times[row['seconds']]+=1
        if total==0:categories['zero_denominator']+=1
        else:
            eligible+=1;ratios+=Fraction(parsed,total)
            categories['full' if parsed==total else 'none' if parsed==0 else 'partial']+=1
    observed=Counter();parsed_counts=Counter()
    for (t,p),n in joint.items():observed[t]+=n;parsed_counts[p]+=n
    need(sum(categories.values())==len(rows),'paper_category_partition')
    macro=ratios/eligible if eligible else None
    micro=Fraction(totals['versions_parsed'],totals['versions_total']) if totals['versions_total'] else None
    def rational(v):return {'numerator':v.numerator,'denominator':v.denominator,'value':float(v)} if v is not None else None
    return {'schema_version':1,'evidence':'verified_frozen','scope':'assigned_publications_paired_by_private_id','units':{'counts':'publications_or_versions','ratios':'fraction','paper_seconds':'seconds'},'denominator':len(rows),'cohort':'full_assigned_rows','time_window':'historical_frozen_coverage','processed':len(rows),
            'counters':dict(totals),'joint_histogram':[[t,p,n] for (t,p),n in sorted(joint.items())],
            'observed_versions':histogram(observed),'parsed_versions':histogram(parsed_counts),
            'categories':dict(categories),'positive_denominator_papers':eligible,'macro_parsed_fraction':rational(macro),
            'micro_parsed_fraction':rational(micro),'paper_seconds':histogram(times),'version_key_membership':'unavailable',
            'caveat':'Finalized trees under frozen include_partial policy; not semantic accuracy or historical version membership. Paper seconds overlap workers and may reuse checkpoint statistics; not end-to-end time.'}


def reconcile(actual,summary,distribution):
    expected=summary['coverage']
    need(actual['processed']==expected['processed_papers']==expected['assigned_papers'],'coverage_cohort_mismatch')
    need(actual['counters']==expected['counters'],'coverage_frozen_counter_mismatch')
    measured=actual['paper_seconds'];frozen=distribution['paper_seconds']
    need(measured['n']==frozen['n'] and len(measured['histogram'])==len(frozen['histogram']),'timing_histogram_mismatch')
    for a,b in zip(measured['histogram'],frozen['histogram']):
        close(a[0],b[0]);need(a[1]==b[1],'timing_frequency_mismatch')
    for k in ('sum','mean'):close(measured[k],frozen[k])
    for k,v in measured['quantiles'].items():close(v,frozen['quantiles'][k])


def read_coverage(path,expected_sha,ids,inputs,summary,distribution):
    inputs.track(path,expected_sha)
    need(len(ids)<=inputs.limits['max_rows'],'coverage_row_budget')
    # Same strict production adapter: full exact header, no missing assigned rows.
    rows,missing=coverage(path,ids)
    need(not missing,'missing_assigned_coverage')
    inputs.track(path,expected_sha)
    result=aggregate(rows);reconcile(result,summary,distribution)
    return result,rows


def combine(parts, summary, distribution):
    # Reconstruct only paired count frequencies, never join marginal histograms.
    joint=Counter();times=Counter();counts=Counter();categories=Counter();ratio_sum=Fraction(0);eligible=0
    for p in parts:
        for t,v,n in p['joint_histogram']:joint[t,v]+=n
        for seconds,n in p['paper_seconds']['histogram']:times[seconds]+=n
        counts.update(p['counters']);categories.update(p['categories']);eligible+=p['positive_denominator_papers']
        m=p['macro_parsed_fraction']
        if m:ratio_sum+=Fraction(m['numerator'],m['denominator'])*p['positive_denominator_papers']
    n=sum(joint.values());observed=Counter();parsed=Counter()
    for (t,v),freq in joint.items():observed[t]+=freq;parsed[v]+=freq
    def rat(x):return {'numerator':x.numerator,'denominator':x.denominator,'value':float(x)} if x is not None else None
    result={**parts[0],'processed':n,'denominator':n,'counters':dict(counts),'joint_histogram':[[t,v,f] for (t,v),f in sorted(joint.items())],
            'observed_versions':histogram(observed),'parsed_versions':histogram(parsed),'categories':dict(categories),
            'positive_denominator_papers':eligible,'macro_parsed_fraction':rat(ratio_sum/eligible if eligible else None),
            'micro_parsed_fraction':rat(Fraction(counts['versions_parsed'],counts['versions_total']) if counts['versions_total'] else None),
            'paper_seconds':histogram(times)}
    reconcile(result,summary,distribution)
    return result
