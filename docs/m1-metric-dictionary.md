# M1 metric dictionary

Rubric reviewed 2026-11-30: https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/crawling/
(section Report Requirements). This maps available measurements; it does not certify rubric compliance.
Canonical fields below belong to summary.json unless distributions.json is specified.

| Rubric / field | Formula, unit and sample count | Interpretation / gap |
|---|---|---|
| Publications: coverage.assigned_papers, exported_papers, paper_export_rate | exported / assigned; papers, fraction; discovery_status counts assigned rows | Assigned IDs include unsuccessful discovery; exported means paper metadata available, not all stages succeeded. |
| Version metadata: coverage.metadata_versions_total, metadata_versions_succeeded, metadata_version_success_rate, metadata_status | succeeded / version rows; versions, fraction | Version rows follow scheduled source jobs; cannot independently prove all historical versions were scheduled. |
| Source: coverage.source_coverage_rate, tex_availability_rate, source_status | (succeeded + no_tex) / version rows; succeeded / version rows | no_tex is terminal coverage, not TeX downloaded. failed remains failed. |
| Size: source.mean_compressed_bytes, mean_unpacked_bytes, mean_kept_bytes | sum measured bytes / corresponding *_sample_count; bytes/version | unpacked includes all members; kept only .tex/.bib, removes more than figures. Compressed and unpacked are different baselines. No matched-cohort percentage reduction is supplied; separate means cannot establish it. |
| References: references.mean_paper_union_with_snapshot, paper_union_sample_count | sum nonmissing reference_count of exported papers / sample count; entries/paper | Union across successful snapshots, including legacy. Includes references without arXiv IDs. Missing differs from measured empty (zero). |
| Version references: references.mean_per_successful_version, successful_version_sample_count | sum counts / successful nonnull version snapshots; entries/version | Excludes version=0 legacy snapshots (legacy_snapshots_excluded). Semantic Scholar version correspondence unverified. |
| Reference success: coverage.reference_version_success_rate, reference_status | succeeded version snapshots / all version snapshots | Query success proxy, not completeness/accuracy of each reference's metadata; rubric reference-metadata success remains a gap. |
| Published reference pool: references.paper_union_rows_with_arxiv_id | count of deduplicated citing-paper/reference-arXiv pairs | Not number of raw bibliography entries. |
| Time: performance.active_wall_seconds, mean_active_seconds_per_assigned_paper | sum measured session wall seconds; divide by assigned count | Overlapping sessions counted separately; partial sessions imply partial total. Not end-to-end group elapsed. |
| Time: performance.calendar_elapsed_seconds | max recorded end - min recorded start; seconds | Includes gaps; combined implementation uses frozen run_metrics timestamps. Not a sum of four spans. |
| Per paper: performance.paper_observed_span_mean_seconds, paper_observed_span_sample_count | summed observed spans per ID, mean over measured IDs; seconds/paper | Worker overlap and waits included. Not CPU time. |
| Discovery: performance.discovery_observed_span_seconds | sum per-run discovery event max-min elapsed; seconds | Observed span, may include concurrent work/waits; missing logs mean unknown. |
| RAM: performance.rss_peak_bytes | maximum sampled process RSS; bytes | Group maximum of session peaks, not simultaneous full-system RAM. Missing observations remain unknown. |
| RAM: performance.rss_time_weighted_mean_bytes, rss_sampled_seconds | sum(left RSS * positive sample interval) / total sampled seconds; bytes | Sampling intervals, not unweighted range means; missing resource logs excluded. |
| Disk: performance.disk_observed_peak_bytes, disk_peak_scope | max measured peak only for compatible scopes; bytes | Touched-path logical bytes, not historical full dataset peak. Mixed scopes yield null. |
| Output: performance.export_snapshot_logical_bytes | sum export file sizes; bytes | Export size only. final_data_logical_bytes is null by default; optional data scan is final tree size, not peak. No scan in this notebook. |
| API waiting (per_range only): performance.api_wait_seconds | recorded pacing/rate-limit seconds by service | Legacy module may use zero for unmeasured waits; zero is not evidence of measurement. Concurrent waits cannot be subtracted to infer compute time. effective_crawler_seconds / effective throughput are heuristic and must not be used as rubric runtime. Combined module omits waits; preserve per-range evidence only. |

Combined ratios use summed counts; source/reference means use valid sample counts;
RSS means use sampled seconds. Null denotes unavailable/zero denominator. A real
measured zero remains zero. Partial performance coverage is not extrapolated.

## Executable chart inputs for the next book task

- `summary.json`: coverage.discovery_status, metadata_status, source_status,
  reference_status for status bars; use their own denominators.
- `distributions.json`: source_sizes.compressed_bytes/unpacked_bytes/kept_bytes
  for separate distributions (unpaired samples; never zip to infer reduction);
  references_per_successful_version and paper_observed_spans_seconds.
- `per_range/<key>/summary.json`: compare coverage counts/rates, source sample
  counts and means, session time, observed peaks and API wait evidence.
- Build charts during MyST/Jupyter Book compilation. CI reads only these files;
  no Drive credentials, crawling or static screenshot charts are required.

## Acceptance limitations

Export validation verifies the frozen tables and counters, not the original
source corpus or completeness of version discovery. Runtime stability is checked
with active markers and bounded size/mtime receipts; concurrent remote writers
cannot be excluded by FUSE alone. Operator confirmation that writers stopped is
mandatory. Completion markers are not cryptographically bound to exports; final
snapshot choice needs human review. Full-source integrity and real four-range
acceptance remain pending until the Colab audit is run and reviewed.
