# Prepare supplemental metrics (read-only)

This is phase 1 evidence recovery, not a benchmark. Base main is `77b35da1c7b2c18df5d618b193e531dccec5428a`. No crawler/parser/matching/export/train/eval execution, network APIs, source-content reads, production changes, baseline handoff changes or arXiv-report edits. Four real ranges still require independent operator acceptance. Synthetic tests are not real Colab acceptance.

## Immutable sources and adapters

`config/supplemental-metrics-pins.json` comes from immutable Git bytes of arXiv-report `8bad0177dc906b535091e6f7bb00661224b91506`: both twelve-file expected-hash fixtures, data handoffs and M2 source expectations were checked against those hashes. Pins include exact M1 export IDs/manifests, forty-five contributing run IDs, M2 coverage/historical manifest/table bindings and source hashes. A code-level digest guards production pins. Overrides change paths only, never expected hashes. No expectations are learned from Drive. The report repository was cloned bare to temporary scratch for this read; its working tree was not touched.

M1 producer `768f065a270df66f0272be53da6ec561fa55cab3` is materially stricter than M1 helper on current main: frozen runtime receipt matching, incomplete wall coverage and wait-log attestation must be retained. The supplemental adapter implements that contract directly with bounded inputs; it never imports crawler. Tests run the unchanged historical suite in a disposable clone at that exact SHA. Schema-3 export manifest, run_metrics and exact producer paper_metrics population columns are hashed; assignment fingerprint and exact contributing session IDs reconcile to pinned report provenance. Other M1 export payloads inherit frozen report validation; they are not redecoded or freshly exported. Do not claim full-source revalidation.

M2 producer receipt in the frozen handoff states source `1f1ee64f3b7f349075b0221e109791749f60971e`; its reviewed report HEAD is `7491e5b3ff241005988a436754847124bafde008` in arXiv-report, not an arXiv parser revision. Reuse `m2_report.common.coverage`, strict JSON/numeric/privacy primitives, frequency/Type-7 helpers and exclusive FUSE promotion. M2 contracts remain unchanged. Four CSV hashes bind actual counts; old manifest SHA/table lineage is inherited from the verified frozen handoff. The 596 MB parser manifest, all Parquets and all audit payloads are never opened here. Current stat is not content verification.

Runtime dependency: only locked PyArrow 23.0.1, because reviewed M2 primitives import its contract schemas. No crawler libraries or unrelated Colab upgrades. CI uses the existing unchanged M2 test lock as test tooling plus the supplemental runtime lock, Python 3.12 and 3.14.7; actual operator Python/imported package versions are printed.

## Operator workflow

1. Open `notebooks/prepare_supplemental_metrics.ipynb` on CPU Colab. Set the exact tested implementation SHA from SUPPLEMENTAL_IMPLEMENTATION_REPORT.md. Clone only into fresh SSD `/content/arxiv-supplemental-code`, with CREATE_CODE_CHECKOUT explicitly enabled. Never switch/reset shared Drive code. Docs-only commit can point to the preceding tested implementation commit.
2. Cell 2 checks origin/SHA/clean/module before import. Dependency install is optional; after installation it deliberately stops and requires restart. Loaded dependency/code mismatch requires restart. Restart loses in-memory audit, so rerun preflight.
3. Cell 3 paths: first canonical corpus is the original root-level shortcut; its recovery/report-only datasets root stays separate. Three other canonical roots are under datasets. Verify physical shortcut targets in Drive; names alone are not authority. Handoff roots default to existing m1-report-handoff and m2-report-handoff. Expected IDs are generated inclusively from pinned assignment bounds, exactly 5,000 per range. Explicit path overrides are allowed with the same frozen export ID/hash; no latest selection. Resolve root alias/nesting/links and stop writers; do not remove active markers yourself.
4. Cell 4 is cheap direct stat and immediate session directory inventory. INSPECT_SESSION_METADATA is false by default; opt in only for bounded receipt scalars. It does not recurse, read large manifest/audit or decode tables. Private session identifiers are not public output.
5. Optional `RUN_DRIVE_SMOKE` exercises the exact synthetic factory/preflight/scanner/publisher/handoff in a unique disposable output outside frozen roots. It leaves reviewable synthetic outputs, reads no production artifacts and never alters permissions. This helper is exercised in local/CI tests; actual Drive FUSE validation remains pending until the operator runs it.
6. Cell 5 requires RUN_PREFLIGHT and FROZEN_CONFIRMED. Hash both frozen handoffs, selected export manifest/run/population files and CSVs; bounded telemetry readers then reconcile exact run IDs and copies. Missing optional telemetry is a gap; conflicts/invalid required bindings stop. Existing current telemetry remains separate candidate evidence, not an amendment to baseline history. No guessed wait receipts, historical version keys, stop times or throughput.
7. Cell 6 opt-in storage scan by explicit range keys. Each canonical scan includes disjoint M1 and parsed categories. Recovery is scanned separately, excluded from canonical totals. A single range can be scanned at a time within the same audited process. Counts/digest/start/end/config binding are retained, not a huge public path list. No cache/resume across restarts. Sequential scans have different observation windows; they are not one simultaneous snapshot. Changes require fresh preflight.
8. Cell 7 review all groups. A partial inventory exposes lower bounds and null complete totals; storage unavailable differs from zero. M1 frozen performance remains unchanged. M2 paired counts and exact timing frequencies reconcile to pinned per-range/group handoff. No full end-to-end parser time, worker-inclusive RAM, historical final/peak storage, semantic QC or virtual M1 recovery cohort is invented.
9. Cell 8 publish only after review, normally four complete canonical scans. APPROVE_PARTIAL_INVENTORY is explicit for a separately labeled partial result; it does not turn unavailable into complete. New destination only, outside all canonical/recovery/export/handoff inputs. All consumed small bytes and root/config/code bindings recheck before completion. Staging uses exclusive promotion with FUSE fallback; final checksum readback precedes completion marker. Cleanup only touches the destination reserved by this invocation.
10. Cells 9–10 verify snapshot, preserve independent fourteen-file SHA map, then opt-in handoff to a new directory. Maximum 10 MB; no private audit/CSV/complete marker/session logs/IDs in handoff. Send outputs of inventory, preflight, scans, review and verification for separate real-data acceptance. Only a later task integrates arXiv-report.

Private snapshot contains `audit.json` and `publications.csv` in addition to fourteen public files and `complete.json`. A shared Drive output may already be group-readable: private means excluded from handoff, not ACL isolation. Prefer an operator-owned private destination for keyed data; this tool does not change sharing.

## Minimal tested API

```python
from supplemental_report.preflight import production_specs, preflight, scan_storage
from supplemental_report.publish import publish, handoff
specs = production_specs(project_root, overrides={})
result = preflight(specs, {"m1": m1_handoff, "m2": m2_handoff},
                   frozen_confirmed=True, expected_revision=reviewed_exact_sha)  # Fresh clean checkout/process only.
for spec in specs:
    result = scan_storage(result, spec.key, scratch_parent=ssd_scratch)
config_hash = result["provenance"]["config_hash"]
snapshot = publish(result, new_private_destination, config_hash=config_hash)
handoff(snapshot, new_public_destination)
```

This API is tested using synthetic mode explicitly; do not execute the production example before the notebook gates. `additional_evidence` defaults empty; nonempty inputs fail closed until an independent exact-receipt/scope adapter is reviewed. No personal Colab files are fetched.

## Budgets, completeness and privacy

Input defaults: 256 MiB/file, 1 GiB consumed total, two million rows/file, 1 MiB/line; strict JSON duplicate/nonfinite checks, exact CSV headers and run/assignment identity. Event JSONL accepts a truncated final line only as partial; malformed interior and invalid timing/order fail. Frozen summary equality gates per-session resources/logs; any extra/later receipt is a candidate. Two conflicting copies of any artifact fail closed. Invalid intervals never bridge missing time. Waits require the entire pinned producer protocol; incomplete=true wins over finished_at.

Storage DFS uses bounded depth/open iterators and SQLite directory-identity spill in operator SSD scratch: defaults five million files, one million directories, depth 64, 100,000 entries per directory, one hour, 512 MiB spill budget. It never opens corpus files. Nested links/nonregular paths, stat errors, mutation during local observation and budget hits give partial results, with conservative null complete category totals. One-pass sum-of-SHA stat digest includes private relative paths and metadata; it is an observation receipt, not a tree content hash. Logical bytes count each regular path, hardlinks flagged; physical quota/deduplicated allocation unknown. No automatic second full tree walk. Source/tex role determines retained TeX/BibTeX; ambiguous/history paths go to other. Selected export is a nonadditive subset, recovery stays separate. Audit missing is not_present, not evidence BibTeX is missing. `_parts` is recursively measured, not copied from manifest declaration.

Fourteen fixed public files: summary, metric dictionary, provenance, M1 telemetry, M2 coverage, storage, and per-range summary/M2 coverage (eight). Strict JSON schema/version/finite numbers; JSON keys and strings screened separately so numeric lookalikes remain exact. No IDs, arbitrary private paths, emails or tokens. No raw logs, auth configuration, content, BibTeX or citation keys. Real-valued means and quantiles are not rounded to bypass privacy.

## Reproduction (synthetic, offline)

```bash
python -m venv /tmp/supplemental-venv
/tmp/supplemental-venv/bin/python -m pip install -r requirements-supplemental-test.txt
PYTHONPATH=src /tmp/supplemental-venv/bin/python -m pytest tests/test_supplemental_*.py -q -s
PYTHONPATH=src /tmp/supplemental-venv/bin/python -m pytest tests/test_m1_report.py tests/test_m2_report_*.py tests/test_export.py tests/test_metrics.py -q
PYTHONPATH=src /tmp/supplemental-venv/bin/python tests/run_supplemental_frozen_m1.py
```

The historical regression helper needs Git history; CI uses fetch-depth:0. No Drive credentials, no real parser/crawler run, no network tests. Supplemental runtime modules have no pipeline/network imports. Workflow contains no deploy/merge/publish action.

Optional manifest rehash: `REHASH_HISTORICAL_M2_MANIFESTS=False` by default. If explicitly enabled, stream SHA-256 only (no JSON load), max 1 GiB per historical manifest; raise the total consumed-byte budget explicitly if necessary. The expected SHA still comes from pinned frozen provenance. This never upgrades inherited table lineage to newly verified tables. Publication rechecks those opted-in bytes too.

The runtime-only lock and test-only lock are separate: the latter adds pinned httpx/defusedxml and transitive dependencies solely for unchanged crawler regressions using mock transports. No real service is contacted by those tests.

Storage limits are cooperative between filesystem calls; a single stalled FUSE stat/scandir can exceed the requested elapsed budget. The operator may need to stop such a runtime. No full-tree immutability is claimed. Unknown paper folders are counted separately from authoritative assigned folder membership; ambiguous source paths remain other. Selected export has a bounded direct stat subtotal and is never added a second time to canonical totals.

`oracle.verify_git_oracle(bare_git_dir)` is an offline development check against the pinned report commit. It verifies both fixtures, all 24 exact handoff bytes and extracted assignment/export/coverage producer bindings; it does not download files or write either repository. Runtime validation needs only the committed guarded pins, not an online GitHub connection.

## Review a49f5da remediation

Every output/scratch comparison uses resolved paths while retaining the symlink-ancestor rejection. Publication/handoff reject equality, ancestry and descent against canonical, recovery, explicit exports, both full handoff roots, snapshot and code checkout. Recheck before mkdir/promotion. Scratch parent may be an ancestor such as /content, but never inside/equal an input; the exclusively reserved child is also checked before fixture/SQLite writes. Smoke validates scratch before creating output and includes exports in its forbidden roots. No cleanup of pre-existing paths.

Historical producer clocks are independent observations: monotonic elapsed is captured before resource/checkpoint I/O; UTC can be delayed or adjusted. Positive finite monotonic intervals remain the basis of candidate RSS and event spans. UTC syntax is strict, but offset/backwards steps are clock_quality diagnostics, not arbitrary two-second gates. Private per-artifact and public per-range diagnostics expose sample count, backwards steps and maximum absolute UTC/elapsed offset. Invalid monotonic/numeric/identity/schema data still fails closed with an artifact-specific code; it is never repaired or bridged. Frozen baselines and no_new_complete_telemetry stay unchanged; exact wait attestation remains mandatory.

Production preflight now requires expected_revision, an exact reviewed SHA. Imported source/revision identity, clean Git state and installed/imported dependency versions are rechecked before preflight, each scan, publish and default verify/handoff. The binding includes all supplemental modules, reused M2 init/common/metrics/publish and the runtime lock. A checkout transition requires a fresh process even when code bytes match. Notebook refuses unattested preloaded report modules. Producer historical SHAs are separate from this execution SHA; synthetic mode remains explicitly non-production and needs no reviewed production SHA.

Cell 6 invalidates snapshot, binding, verified marker and public expectations on every attempted rescan. Cell 8 remembers exact audit/result evidence seals, config, marker SHA and all independently captured output hashes. Cells 9/10 require the current frozen audit and that exact binding; failed verification/handoff clears all snapshot expectations. Repeating verification revalidates bytes and current state. Notebook has no historical-snapshot mode: lifting freeze invalidates its current workflow. The separate low-level handoff(snapshot, destination) API is an explicitly chosen immutable historical copy, not the notebook default, and still enforces marker/hash/privacy/boundary gates.
