# Supplemental deadline runbook

Deadline: **2026-12-04 23:59 GMT+7**. Stop new development by 22:29. Skip optional API/benchmark with fewer than three hours remaining. No generalized checkpoint/resume or new scanner/Drive API is needed: a reviewed partial inventory is supported by PR #63.

## Secure the baseline first

Use `notebooks/prepare_supplemental_metrics.ipynb` from PR #63. Its runtime pin intentionally remains **fe3499b97d0f90611201c613007af2e00a699fa6**. Do not repoint it at the deadline helper branch. Restart after dependency/imported-checkout changes. Preserve all frozen roots and the original 12+12 handoff files.

If the original AUDIT still matches config/freeze/receipts, review its partial inventory and continue Cells 7–10. Changing only the handoff destination does not require rerunning Cell 3, which resets AUDIT. If AUDIT was lost:

1. Use the clean reviewed runtime on local SSD, check pinned dependencies, restart when necessary.
2. Set `STORAGE_BUDGETS = Budgets(max_seconds=20)` in Cell 3 before preflight. New budgets invalidate the old config/AUDIT; run all four preflight gates again.
3. Enable preflight/freeze opt-ins only after the operator has stopped every writer. FUSE receipts alone do not establish freeze.
4. Scan four explicit ranges with the existing scanner; expect partial. Twenty seconds is a cooperative traversal budget **per tree**, not a guaranteed upper bound for a blocked Drive call. Do not increase the budget to chase completeness.
5. Confirm AUDIT exists, blockers empty, assigned=20,000 and coverage=verified_frozen. Review canonical, recovery and selected-export scopes separately. Only complete/verified-current-metadata/direct-entry-stat-only regular-file stats are usable. `_parts` is a directory. Do not sum direct stats with traversal lower bounds.
6. Explicitly approve partial inventory in Cell 8 after review. Complete totals and group direct-parsed totals stay null on partial. Never manually manufacture/reseal results.
7. Cell 9 verifies current binding/freeze and all 14 readback hashes. Cell 10 uses a fresh unique destination, never overwrites a handoff. Preserve the independently reviewed receipt for report intake.

Preparing this runbook does not execute production. The separate report branch builds from unchanged frozen data while awaiting a verified handoff.

## Separate keyed projection, not released

Use a separate process from this helper branch after the snapshot is secured:

```bash
PYTHONPATH=src python -m supplemental_deadline.projection \
  --snapshot /path/to/verified-private-snapshot \
  --expected-marker-sha256 INDEPENDENT_REVIEWED_MARKER_SHA256 \
  --out /path/to/new-private-projection-review
```

The expected marker hash comes from the verified receipt, not a hash calculated merely to bless arbitrary current files. This reuses the snapshot whitelist/hash/destination gates and checks exact ID membership, per-range counts and paired joint aggregates against verified rows. Output fields are arXiv ID, range and eight coverage counters. No timings, raw text/BibTeX/logs, private paths or audit dumps. It does not change the fourteen-file handoff. Review the CSV hash and `review_manifest.json` separately; status is `prepared_for_review_not_released`. Do not commit/copy the private snapshot or automatically release the projection.

## Optional CPU cohort, prepared but not run

Only run after baseline handoff verified and report fallback builds. Use a separate clean SSD checkout of the **frozen M2 parser 1f1ee64f3b7f349075b0221e109791749f60971e**. Its actual CLI supports explicit output, no-resume, include-partial, one worker and per-publication timeout. Install the supplemental runtime lock plus `psutil==7.2.2`; pyarrow must be 23.0.1. Execution/freeze/baseline/report gates default false.

```bash
PYTHONPATH=src python -m supplemental_deadline.benchmark \
  --snapshot /path/to/verified-private-snapshot \
  --expected-marker-sha256 INDEPENDENT_REVIEWED_MARKER_SHA256 \
  --parser-repo /local/clean-parser-1f1ee64 \
  --out /local/new-private-benchmark-review \
  --deadline 2026-12-04T23:59:00+07:00 \
  --per-range 5 --seed 63 --max-seconds 600 --max-bytes 1073741824 \
  --execute --frozen-confirmed --baseline-verified --report-ready
```

Default cohort: five publications per range, deterministic hash rank within positive observed-version strata 1/2/3+ (zero-version rows excluded explicitly), round robin. Sizes are recorded after staging; this is not size-stratified or representative for extrapolation. Copy/hash **all versions of only the selected publications** into an isolated input tree; parser outputs/checkpoints use a different owned tree. Canonical inputs remain read-only. Staging is separately bounded; wrapper wall/disk budgets kill the process group including workers. Budget checks may overshoot a sampling interval or blocking metadata call. Peak disk/RSS are sampled, not exact high-water marks.

Review artifacts contain private IDs, exact commands/paths, input hashes and per-publication parser coverage separately from aggregate JSON/resource CSV. Wall scope includes local staging/parser/monitoring, excludes installation/prior downloads/Drive sync. Concurrent process-tree RSS sums can double-count shared pages and miss between-sample peaks; mean covers live sampled intervals only. Parser per-paper seconds retain their own scope. Check failures, actual denominators, parser errors and input receipts before accepting aggregates. Incomplete runs remain incomplete. No M1 live crawler benchmark is scheduled; full-population runtime/storage and extrapolations remain unavailable. No automatic report registration, merge or deploy.

### Concurrent disk observations

The live sampler treats disappearing files/directories during atomic parser renames as unstable observations: byte fields are null, with a disappearance diagnostic, not zero. The next scheduled observation retries within the existing wall/disk gates; three consecutive unstable observations stop the process group with `disk_sampling_unstable`. Permission/I/O errors and symlink/nonregular/file-budget violations stop immediately with a sanitized diagnostic. RSS samples and resource CSV/review JSON are retained on these handled failures.

Any unstable/error disk observation marks disk sampling partial and prevents `benchmark_complete=true`, even if parsing finishes. Disk peaks use only stable observations and are not exact high-water marks. Post-exit output validation remains strict (`os.walk` errors propagate); a failed final validation leaves final output bytes null and the result incomplete. Never promote a skipped path or an unreadable directory to zero bytes.
