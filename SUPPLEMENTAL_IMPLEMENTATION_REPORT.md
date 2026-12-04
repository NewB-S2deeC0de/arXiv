# Supplemental M1/M2 metrics — implementation report

Ngày bàn giao: **04/12/2026**, Asia/Ho_Chi_Minh. Branch **feat/prepare-supplemental-metrics**. Công cụ phase 1 để chuẩn bị bằng chứng từ artifacts sẵn có; chưa có số đo production mới hoặc nghiệm thu Colab/Drive.

## Revision và phạm vi

- Fetch main trước khi tạo branch: **77b35da1c7b2c18df5d618b193e531dccec5428a**, đúng baseline giao việc, không có thay đổi main mới phải tích hợp tại thời điểm tạo branch.
- Commit implementation ban đầu: **eff684dc9ac7cd69f765c17c89338443eab4bc0b**.
- Commit guard notebook: **558fa5cc7ec20bad72a389071bddee947e789244**, thêm các notebook guard xóa cached results khi config/freeze/additional evidence mất hiệu lực. Commit implementation cuối để operator pin/review: **1fed11070a32739e5f743fe71b7c2dccfde411e7**, thêm group totals của historical declared output/parts, giữ tách khỏi current scans và historical full-final/peak null. Notebook bàn giao pin chính SHA cuối này.
- Commit tài liệu bàn giao tiếp theo thêm báo cáo và thay placeholder SHA trong notebook; không đổi runtime modules/dependencies/tests đã kiểm chứng. HEAD cuối và CI exact HEAD được cung cấp trong phản hồi bàn giao. Không nhúng SHA của chính commit chứa báo cáo vì gây vòng tự tham chiếu.
- Worktree riêng từ origin/main; không reset/switch main hoặc shared Drive checkout. Không merge, deploy, HF publish hoặc sửa arXiv-report. Không thay đổi bất kỳ crawler/parser/matching/standardization/M3 source, requirements cũ, config release hay artifact/handoff production nào. Chỉ fixtures synthetic và immutable Git objects được dùng để kiểm thử.

## Đối chiếu nguồn đã freeze

Đã đọc toàn bộ SUPPLEMENTAL_METRICS_CODEX_IMPLEMENTATION.md. Đã đối chiếu M1 docs/dictionary/notebook/tests/report_preflight/m1_report tại **768f065a270df66f0272be53da6ec561fa55cab3**, telemetry/storage/config/export/disk_usage và M2 parser/parse_colab tại baseline **c1a6ca04b51e5e40eb74d9e9437dbc300a1e6540**, package M2 trên main, E3 corpus pins và report validators/performance pages.

M1 helper trên main **không tương đương producer frozen**: thiếu các gate receipt, incomplete wall completeness và complete wait-event attestation. Supplemental không gọi helper này; adapter riêng giữ strict frozen receipt equality, per-session wall, positive resource intervals, exact wait-log coverage/pairing và unavailable khi thiếu evidence. Historical regression suite chạy nguyên vẹn trong clone tạm tại producer 768f065, không ghi đè helper trên main.

Đã clone bare riêng vào scratch để đọc **arXiv-report 8bad0177dc906b535091e6f7bb00661224b91506**, không đụng working tree report. `oracle.verify_git_oracle` thực sự kiểm cả hai expected-hash fixtures, **24 handoff files**, nguồn validators và assignment/export/session/coverage bindings từ Git bytes bất biến. Guarded pins giữ exact M1 export IDs/manifests, 45 run IDs, M2 coverage và historical manifest/table SHA. Không tạo expectations từ Drive copy.

M2 frozen provenance ghi producer code **1f1ee64f3b7f349075b0221e109791749f60971e**. **7491e5b3ff241005988a436754847124bafde008** là reviewed report HEAD trong arXiv-report, không phải parser revision. Công cụ kế thừa lineage đã verified của snapshot này, trực tiếp verify coverage bytes; không tuyên bố decode/hash lại ba Parquets. Historical parser manifest chỉ streaming hash nếu operator bật option riêng; mặc định không đọc manifest 596 MB hoặc audit ~30 GB.

Rubric truy cập được ngày **04/12/2026**: [M1 Report Requirements](https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/crawling/), [M2 Report Requirements](https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/parsing/). Mapping trong metric dictionary: thời gian/RAM/storage phải có scope, M2 publication coverage dùng paired rows. End-to-end CPU Colab và full-system memory vẫn là gap; không tuyên bố full rubric compliance.

## Deliverables và quyết định thiết kế

**25 files mới so baseline**, gồm:

- `src/supplemental_report/{common,storage,m1_telemetry,m2_coverage,preflight,publish}.py` và package init.
- Thêm `oracle.py` để kiểm immutable Git pins offline; `synthetic.py` và `smoke.py` dùng chung fixture factory đã test cho tiny disposable Drive smoke. Không import pipeline hoặc network clients trong report runtime.
- `notebooks/prepare_supplemental_metrics.ipynb`: Cells 1–10, CPU, outputs rỗng, exact code pin/clean-origin/dependency/restart gates, inventory/preflight/storage/review/publish/handoff tách biệt, tất cả action flags mặc định false.
- `docs/prepare-supplemental-metrics.md`, `docs/supplemental-metric-dictionary.md`, guarded `config/supplemental-metrics-pins.json`.
- Runtime lock chỉ PyArrow 23.0.1 vì reused M2 contract primitives import PyArrow. Test lock riêng tái sử dụng M2 test lock và thêm httpx/defusedxml/transitive pins cho unchanged mocked crawler regressions. Không cài crawler stack vào notebook.
- Synthetic tests, historical M1 regression runner và `.github/workflows/supplemental-report.yml`: Python **3.12 + 3.14.7**, push/PR/dispatch, full Git history, không deploy/credentials/Drive.

**Input và provenance:** exact bốn ranges/5.000 IDs, canonical/recovery roots tách biệt, alias/nested/link/active-marker gates, fixed 12+12 input allowlists/hashes, selected schema-3 export manifest + run_metrics + authoritative paper_metrics population hash, coverage SHA/schema/IDs/counters/timing reconcile. Optional missing telemetry là gap; artifact-copy conflicts fail closed. Config, consumed hashes/receipts, code/dictionary/pins hashes và evidence/result seals được bind/recheck. Existing M1/M2 contracts không đổi.

**Storage:** iterative scandir/stat, không source payload reads, SQLite spill cho visited directory identities, bounded depth/file/dir/entries/time/scratch. File stat được đọc lại không dùng DirEntry cached stat để bắt mutation cục bộ. Logical bytes phân nhóm disjoint canonical corpus/logs/metrics/progress/exports/other và parsed core/metadata/audit/parts/other. Unknown paper folders được đếm; ambiguous paths vào other. Recovery riêng, không cộng vào canonical total; selected export subtotal nonadditive; virtual recovered cohort bytes null. Partial scan giữ lower bound/null complete totals; absent audit/parts khác unavailable. Digest/stat/timestamps private; public so current metadata với historical/previous-stat checkpoint theo đúng scope, không force equality hoặc suy content mutation.

**M1:** dedup run và từng artifact giữa canonical/recovery; exact frozen receipt gates, noncontributing sessions excluded. Summary incomplete=true không bị finished_at nâng thành complete. Không cộng cumulative active_wall hoặc wait totals. Resources dùng left-hold positive intervals, không bridge bad order/extend final value; candidate group mean weighted theo sampled seconds. Paper spans đếm exact assigned IDs; discovery dùng actual job stage. Partial final JSONL line được ghi partial; malformed interior/identity/order/numeric fails closed. API waits null nếu thiếu bất kỳ frozen complete-log gate; không có effective crawler throughput. Additional evidence mặc định rỗng, adapter chưa review bị chặn. Kết luận hiện tại luôn no_new_complete_telemetry, baseline giữ nguyên.

**M2:** reuse reviewed coverage adapter, frequency/Type-7 helpers; paired joint histogram và marginals cho cùng rows, full/partial/none/zero-denominator partition, macro/micro fractions exact rational. Mọi counters và exact paper_seconds frequencies/n/sum/quantiles đối chiếu per-range/group frozen aggregates. Parsed là finalized tree dưới frozen include_partial policy, không semantic success/all historical version proof. Private keyed CSV không đi vào public output; không join hai source M1 recovery vào M2.

**Publication:** fixed **14 file** public, strict schema/finite numeric/string-key privacy, numeric lookalikes giữ nguyên; legacy/modern raw IDs, credential fields, paths/email/token bị chặn. Private snapshot thêm audit.json/publications.csv; complete marker cuối sau final destination readback. Reuse exclusive M2 promotion/FUSE fallback, chỉ cleanup directory do invocation sở hữu, không overwrite; handoff rechecks marker expectations/final bytes/whitelist/≤10 MB. Snapshot riêng không patch baseline artifacts.

## Test evidence

Môi trường sạch: **Python 3.14.7**, **PyArrow 23.0.1**, **ijson 3.4.0.post0/yajl2_c** (M2 regression), **pytest 9.0.2**, **nbformat 5.10.4**, **SQLite 3.53.2**, **httpx 0.28.1**. Hai virtualenv riêng: runtime-only và full test lock; pip dependency check exit 0. Runtime-only imports/preflight/smoke isolation PASS, không crawler/parser/matching/standardization imports.

Clean clone tại tested implementation SHA, working tree sạch trước/sau, fresh test virtualenv không system-site-packages:

| Check | Command / result |
|---|---|
| Runtime install | `python -m pip install -r requirements-supplemental-report.txt` — exit 0, chỉ PyArrow runtime |
| Clean test install | `python -m pip install -r requirements-supplemental-test.txt` — exit 0 |
| Supplemental | `PYTHONPATH=src python -m pytest tests/test_supplemental_*.py -q -s` — **87 passed (68.83 s)**, exit 0, exit 0 |
| Current M1/M2 report regressions | `PYTHONPATH=src python -m pytest tests/test_m1_report.py tests/test_m2_report_*.py tests/test_export.py tests/test_metrics.py -q` — **125 passed**, exit 0 |
| Frozen M1 producer | `PYTHONPATH=src python tests/run_supplemental_frozen_m1.py` — **134 passed (17.93 s)**, exit 0, unchanged tests at 768f065 |
| Parser/standardization | `PYTHONPATH=src python -m pytest tests/test_parser_*.py tests/test_a1_gather.py tests/test_a2_*.py tests/test_a3_*.py tests/test_b1_*.py tests/test_b2_*.py tests/test_b3_*.py tests/test_b_publication.py -q` — **504 passed, 608 subtests passed**, exit 0 |
| Additional crawler | `PYTHONPATH=src python -m pytest tests/test_config_ids_secrets.py tests/test_multimonth_ids.py tests/test_sources.py tests/test_progress_schema.py tests/test_progress_recovery.py tests/test_queue.py tests/test_workers.py tests/test_scheduler_retry.py tests/test_scheduler_wait_telemetry.py -q` — **85 passed (3.85 s)**, exit 0; MockTransport/synthetic only |
| Combined clean-clone current regressions | Exact three current-regression argument sets above combined in one pytest invocation — **714 passed, 608 subtests passed (52.11 s)**, exit 0 |
| Compile/notebook | `python -m compileall -q src/supplemental_report`; nbformat validate, every code cell compile, empty outputs, flags/API/stale-cache guards — PASS |
| Bootstrap | `bootstrap('.', '1fed11070a32739e5f743fe71b7c2dccfde411e7')` after updating clean clone — exact commit/dirty=false; initial clean validation at eff684d also PASS |
| Diff | `git diff --check`, staged check; diff so main chỉ additions đúng scope — PASS |
| Immutable oracle | `verify_git_oracle(bare_git_dir)` — **24 exact files**, source/assignment/export/coverage checks PASS |

Không skip/deselect ca nào trong các lệnh kết quả cuối. Một lượt regression đầu thiếu test-only httpx đã được sửa bằng lock riêng. Worker/cross-month mock tests bị treo dưới sandbox hạn chế; chạy lại với worker threads được phép đã pass nguyên vẹn. Không sửa production để làm tests pass. Các lượt bị dừng/timeout trong chẩn đoán không được gọi là PASS.

Memory/safety fixtures: streaming generator **100.000 directory entries**, tracemalloc peak guard **<8 MiB** cho scanner Python heap; file sparse **15.000.000.000 bytes** chỉ stat, read guard chặn corpus payload. Đây không phải RSS/Drive benchmark thật. Tests bao phủ tiny four-range end-to-end, 17/8/7/13 sessions với copies/union/conflicts, incomplete/missing/candidate receipts, wait gates/overlap, JSONL truncation, bad numeric/order, paired ratios/joints/20.000-publication fixture, roots/authority/missing checksums, changed code/config/inputs, budgets/errors/mutation, FUSE rename/copy/readback failures, ownership/no-overwrite/marker-last, 14-file privacy/size, input bytes/mtime unchanged và notebook smoke/opt-in/cache-reset semantics.

Initial implementation CI: [run 47248618666](https://github.com/NewB-S2deeC0de/arXiv/actions/runs/47248618666), exact **558fa5cc7ec20bad72a389071bddee947e789244**, **success** cho cả Python 3.12 và 3.14.7, bao gồm supplemental, current/frozen M1/M2, parser/standardization và mocked crawler regressions. Final implementation CI: [run 47249410242](https://github.com/NewB-S2deeC0de/arXiv/actions/runs/47249410242), exact **1fed11070a32739e5f743fe71b7c2dccfde411e7**, **success** cho cả Python **3.12** và **3.14.7**.

CI HEAD của commit tài liệu bàn giao được kiểm riêng sau push; kết quả exact HEAD cuối nằm trong phản hồi bàn giao, không suy từ workflow definition.

## Operator acceptance còn chờ

Chưa mount/đọc bốn dataset thật, chưa chạy Cell 4–10 trên Colab, chưa đo live storage/telemetry hoặc chứng minh Google Drive FUSE promotion. Synthetic smoke helper đã được test local, operator vẫn phải chạy ở một output nhỏ độc lập trên Drive trước real scan. Không có public supplemental handoff production trong task này.

Sau review: dùng exact pin 1fed110; setup/restart đúng Cell 1–3; review shortcut/canonical vs recovery và Cell 4; chạy synthetic Drive smoke; chỉ bật freeze/preflight khi writers đã dừng; chọn từng range cho Cell 6; review all gaps trước publish; giữ 14 independent hashes rồi handoff đích mới. Private keyed output nên nằm trong folder operator sở hữu: excluded-from-handoff không phải ACL isolation, không tự đổi sharing.

Giới hạn thật: một pass stat + attestation không chứng minh tree bất biến; FUSE inode/mtime có thể thiếu ý nghĩa, một filesystem call treo có thể vượt cooperative time budget. Directory categories conservatively partial khi có lỗi; scans theo range là các time intervals khác nhau, không một instant snapshot. Current tree sau recovery/deletion không trở thành historical final-size/peak bằng chứng. Exact historical version keys, semantic QC, API wait coverage, full pipeline elapsed/worker memory và E2/E3 execution receipts không được tự tạo.

Nếu phase 1 vẫn thiếu: chỉ đề xuất một task benchmark riêng với cohort nhỏ được review, stratify theo observed versions/source size và presence of bibliography, scratch/output độc lập, full lifecycle wall (gồm write/hash/sync nếu claim end-to-end), process-tree RSS sampling và disk high-water measurement có protocol/resume receipts. Sample size dựa budget/variance, không tự gán 100 paper là rubric requirement; không extrapolate sample thành measured full-corpus elapsed. Chưa tạo notebook benchmark, chưa schedule/chạy benchmark.

Chỉ sau operator nghiệm thu output thật mới giao task arXiv-report riêng; giữ nguyên 24 baseline files, tích hợp supplemental như input độc lập và generate figures khi build. Không merge trong task này.
