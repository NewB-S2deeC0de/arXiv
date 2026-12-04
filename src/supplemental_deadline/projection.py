"""Prepare a minimal keyed projection for review; never release it automatically."""
import argparse
from collections import Counter
import csv
from pathlib import Path
import tempfile
from m2_report.publish import atomic_new
from supplemental_report.common import need,safe_path,sha,strict_load,write_json,code_binding,PINS,load_pins,outside_inputs
from supplemental_report.publish import verify_snapshot,public_paths,check_destination

FIELDS=('arxiv_id','range_key','versions_total','versions_parsed','versions_empty','versions_partial','versions_pending','versions_failed','missing','gather_failed')
RUNTIME='fe3499b97d0f90611201c613007af2e00a699fa6'


def reviewed_provenance(p):
    pins=load_pins()
    need(p['production'] is True and p['code']=={'commit':RUNTIME,'dirty':False,'module_hashes':code_binding()},'unreviewed_snapshot_source')
    need(p['freeze_attestation'] is True and p['coverage']=='directly_verified_frozen','unverified_snapshot_source')
    need(p['pins_sha256']==sha(PINS) and p['m1_producer']==pins['m1_producer'] and p['m2_producer_commit']==pins['m2_producer']['commit'],'snapshot_frozen_lineage')


def producer_roots(audit):
    path=Path(audit['config']['pin_path'])
    # Protect the original production checkout as well as the helper checkout.
    return [path.parents[1] if path.name=='supplemental-metrics-pins.json' and path.parent.name=='config' else path]


def prepare(snapshot,destination,*,expected_marker_sha256,production=True):
    snapshot=safe_path(snapshot)
    need(sha(snapshot/'complete.json')==expected_marker_sha256,'independent_snapshot_receipt_required')
    marker=verify_snapshot(snapshot);p=strict_load(snapshot/'provenance.json')
    need(p['production'] is production,'projection_production_mismatch')
    if production:reviewed_provenance(p)
    audit=strict_load(snapshot/'audit.json',max_bytes=64*1024**2)
    destination=check_destination(destination,{'private':audit},snapshot=snapshot)
    outside_inputs(destination,producer_roots(audit))
    rows=[]
    with (snapshot/'publications.csv').open(newline='',encoding='utf8') as stream:
        reader=csv.DictReader(stream)
        need(reader.fieldnames==[*FIELDS,'parsed_fraction','seconds'],'projection_source_header')
        for row in reader:
            need(len(rows)<20000 and None not in row and all(v is not None for v in row.values()),'projection_row_budget_shape')
            key,paper=row['range_key'],row['arxiv_id']
            need(key in audit['rows'] and paper in audit['rows'][key],'projection_unknown_id')
            original=audit['rows'][key][paper];clean={'arxiv_id':paper,'range_key':key}
            for field in FIELDS[2:]:
                v=original[field];need(type(v) is int and v>=0 and row[field]==str(v),'projection_counter_mismatch');clean[field]=v
            need(clean['versions_parsed']<=clean['versions_total'],'projection_invalid_pair');rows.append(clean)
    need(len({r['arxiv_id'] for r in rows})==len(rows),'projection_duplicate_id')
    need(set(audit['rows'])==set(marker['ranges']),'projection_ranges')
    need({(r['range_key'],r['arxiv_id']) for r in rows}=={(k,p) for k,rr in audit['rows'].items() for p in rr},'projection_missing_id')
    need(len(rows)==(20000 if production else strict_load(snapshot/'summary.json')['assigned_papers']),'projection_population')
    for key in [None,*marker['ranges']]:
        rr=[r for r in rows if key is None or r['range_key']==key]
        c=strict_load(snapshot/('m2_coverage.json' if key is None else f'per_range/{key}/m2_coverage.json'))
        need(len(rr)==c['processed'],'projection_range_population')
        for field in FIELDS[2:]:need(sum(r[field] for r in rr)==c['counters'][field],'projection_aggregate_mismatch')
        need(sorted([t,v,n] for (t,v),n in Counter((r['versions_total'],r['versions_parsed']) for r in rr).items())==c['joint_histogram'],'projection_joint_mismatch')
    destination.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.projection-',dir=destination.parent) as tmp:
        staged=Path(tmp)/'review';staged.mkdir()
        with (staged/'publications.csv').open('w',newline='',encoding='utf8') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader();writer.writerows(sorted(rows,key=lambda r:(r['range_key'],r['arxiv_id'])))
        write_json(staged/'review_manifest.json',{'schema_version':1,'status':'prepared_for_review_not_released','production':production,'rows':len(rows),'fields':list(FIELDS),
                   'projection_sha256':sha(staged/'publications.csv'),'source_snapshot_marker_sha256':expected_marker_sha256,
                   'source_public_sha256':{n:marker['checksums'][n] for n in sorted(public_paths(marker['ranges']))},'source_producer_commit':p['code']['commit'],
                   'scope':'publication_ids_and_verified_coverage_counts_no_version_membership_or_semantic_quality'})
        need(sha(snapshot/'complete.json')==expected_marker_sha256,'projection_source_changed');verify_snapshot(snapshot)
        check_destination(destination,{'private':audit},snapshot=snapshot);outside_inputs(destination,producer_roots(audit));atomic_new(staged,destination)
    return destination


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot',type=Path,required=True);parser.add_argument('--expected-marker-sha256',required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();print(prepare(args.snapshot,args.out,expected_marker_sha256=args.expected_marker_sha256))


if __name__=='__main__':main()
