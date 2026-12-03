# M2 prepare-report — báo cáo triển khai để review

Ngày: **02/12/2026** (Asia/Ho_Chi_Minh). Repo đích **NewB-S2deeC0de/arXiv**; không triển khai M2 pages ở arXiv-report.

## Commit và phạm vi

- Branch local: `feat/prepare-m2-report`, tạo từ `origin/main` đã fetch/xác minh tại **`c1a6ca04b51e5e40eb74d9e9437dbc300a1e6540`**.
- **Commit triển khai được kiểm thử:** `aad4126a7b06e416e0796dcccfded90571b5cfbb`.
- Báo cáo này được thêm bằng commit tài liệu tiếp theo; SHA HEAD cuối để review lấy bằng `git rev-parse feat/prepare-m2-report` và được cung cấp trong phản hồi bàn giao. Không thể nhúng SHA của chính commit chứa file vào nội dung file mà không đổi SHA.
- Dùng worktree riêng; không switch checkout Drive hoặc checkout mã nguồn đang dùng. Không push, tạo PR, merge hay deploy trong task này.
- Không sửa file đã track của crawler/parser/standardization/M3/E1/E2/E3, configs release, notebook parse hiện có, hoặc artifact freeze. Không chạy parser/crawler trên corpus thật. Regression suite chỉ thực thi synthetic fixtures theo tests đã có.
- Repo báo cáo đang mở được giữ nguyên các thay đổi do người dùng có trước task; không sửa M1 hoặc viết trang M2 tại đó.

## Đã đọc / đối chiếu

Đã đọc toàn bộ `M2_PREPARE_REPORT_CODEX.md`. Rubric truy cập được: [M2 Parsing](https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/parsing/) ngày **02/12/2026**, gồm Requirement, Report Requirements, Standardization/Deduplication và Grading Criteria. Không có blocker truy cập rubric; mapping chi tiết trong `docs/m2-metric-dictionary.md`.

Đối chiếu baseline C1 schemas, C2 root/dedup semantics, C3 coverage counters và manifest export; A1/A2/A3, integration/adapter, standardization B1/B2/B3 và parse_colab. Đọc M1 reporter/preflight/notebook revision `768f065a270df66f0272be53da6ec561fa55cab3` làm tham khảo, không chuyển assumptions M1 sang M2. Đối chiếu `matching.group_tools`, groundtruth handoff, `matching.release`, training manifest và config E1/E3 để xác định lineage thật.

## Files mới

| Nhóm | Files / chức năng |
|---|---|
| Module độc lập | `src/m2_report/{__init__,common,manifest,metrics,preflight,publish,bootstrap}.py` |
| Notebook | `notebooks/prepare_m2_report.ipynb`: CPU Colab, outputs rỗng, sequential dry-run/opt-in |
| Tài liệu | `docs/prepare-m2-report.md`, `docs/m2-metric-dictionary.md` |
| Dependency lock | `requirements-m2-report.txt`: chỉ report/test dependencies, không toàn bộ crawler/M3 |
| Tests | `tests/test_m2_report_{fixtures,core,streaming,bootstrap}.py` |
| CI | `.github/workflows/m2-report.yml`: offline report tests và synthetic parser/standardization regressions |
| Bàn giao | `M2_PREPARE_IMPLEMENTATION_REPORT.md` |

Không sửa semantics hoặc contract của pipeline. Package tách khỏi `parser` vì `parser.__init__` import pipeline; test subprocess chứng minh import report không import parser/crawler/matching/standardization.

## Quyết định P0/P1

**Audit thiếu/khổng lồ:** range 2024-11→2024-12 và 2025-05 được inventory người vận hành ghi thiếu audit; công cụ không tự chứng minh inventory thật từ local. Tests mô phỏng đúng hai audit thiếu và hai present nhưng không đọc được JSON. Missing audit không chặn verified core khi tables/manifest/coverage đã có bằng chứng; audit-dependent fields luôn null. Present audit chỉ `not_checked`, không đọc/copy/hash mặc định. `deep_audit=True` bị chặn với hướng dẫn cần quy trình riêng có receipt và budget; không âm thầm load hơn 30 GB.

**Manifest 596 MB:** dùng ijson event streaming, giữ 75 scalar paths trong whitelist và 23 critical containers, không materialize errors/warnings/input_fingerprints. Phát hiện JSON truncated/malformed, duplicate critical keys, unknown schema/parser, NaN/Infinity/numeric type sai. Schema 1/parser 1.0.0 adapter theo code thật, output keys `elements/hierarchy/bibtex/coverage.csv`; unknown lịch sử cần adapter và fixture riêng, không fallback load toàn JSON.

**Core verification:** raw SHA256 theo chunk, byte receipts, Parquet footer + decode mọi cột theo batches, exact C1 schema/nullability, counts. SQLite spill uniqueness/joins; graph xử lý từng publication/version theo C2 semantics. Kiểm FK/cross-paper/duplicate edges/citation keys/root/version/multiple parent/cycle/orphan. Shared element giữa versions hợp lệ; root document không được giả là child. Root-only versions chỉ count được, không gán version-key độc lập khi không có edge.

**Scope/counters:** 20.000 assigned IDs production được sinh inclusive từ monthly bounds thật, parser-observed versions đo riêng. Coverage thiếu IDs phải explicit approved partial, không bù zero. `missing` tách status, `gather_failed` overlap failed; pending chặn final. Before/after element occurrences reconcile roots+edges và unique store; BibTeX duplicates/unexportable/unresolved/conflicts giữ riêng. Group ratios và means dùng summed counts/numerators, không lấy mean of means. Histograms exact + quantile linear type 7, null khác zero.

**M3 lineage:** mặc định dùng tracked `config/matching-e3-corpus.json`. Match member duy nhất bằng exact hash ba bảng + manifest, không đoán từ tên range/người. Known mismatch chặn preflight và cùng-snapshot claim; missing receipt là unavailable. Config fingerprint khác path không bị ép identical; parser/schema/include_partial incompatible chặn; policy fingerprints khác cần scoped operator review. `fingerprints.input` chỉ hash sorted paper IDs, không bind source bytes.

**Atomic publication:** snapshot mới qua staging riêng, input rehash trước/sau ghi, seal result/config/code/dictionary binding, no overwrite, complete marker cuối và verify readback. Handoff đúng **12 files**, mặc định <=10 MB, loại audit/manifest/log/checkpoint/raw/IDs; privacy scan và hashes từ complete marker. Không có complete marker/output hoàn chỉnh khi copy/publish lỗi.

## Kiểm thử thực tế

Môi trường local sạch: **Python 3.14.7**, **PyArrow 23.0.1**, **ijson 3.4.0.post0 / yajl2_c**, **SQLite 3.53.2**, **pytest 9.0.2**, **psutil 7.2.2**, **nbformat 5.10.4**. Lock gồm cả transitive dependencies; virtualenv mới không dùng system-site-packages.

| Lệnh / check | Kết quả |
|---|---|
| `python -m pip install -r requirements-m2-report.txt` | PASS, exit 0 trong virtualenv sạch thứ hai |
| `PYTHONPATH=src python -m pytest tests/test_m2_report_*.py -q -s` | **78 passed**, exit 0; chạy lại từ clean local clone của commit triển khai |
| `PYTHONPATH=src python -m pytest tests/test_parser_*.py tests/test_a1_gather.py tests/test_a2_*.py tests/test_a3_*.py tests/test_b1_*.py tests/test_b2_*.py tests/test_b3_*.py tests/test_b_publication.py -q` | **504 passed, 608 subtests passed**, exit 0 ở worktree triển khai; clean clone được đối chiếu ở ghi chú cuối |
| `python -m compileall -q src/m2_report` | PASS, exit 0 |
| Notebook nbformat + compile từng cell + outputs rỗng | PASS trong report test suite |
| `verify_checkout(..., 'HEAD')` ở worktree đã commit | PASS, đúng SHA và dirty=false |
| `git diff --check` / staged diff check | PASS, exit 0 |
| Diff so baseline | Chỉ files mới trong scope report; code parser/crawler/downstream và configs freeze không đổi |

Tests bao phủ end-to-end bốn tiny disjoint ranges, hai audit missing/present unchecked, strict hash/bytes/footer/schema/JSON, corrupt Parquet page, duplicate/out-of-range/partial coverage, no_tex/partial/pending, ratio/dedup semantics, structural graph errors, legitimate cross-version sharing, lineage missing vs mismatch, alternate independently pinned table binding, before/during/after mutation, stale result/pin, failed stage/copy/no overwrite, whitelist/privacy/size, source bytes unchanged, bootstrap wrong SHA/module/remote/dirty, notebook safety.

### Bounded-memory synthetic evidence

- Manifest fixture **143.814.045 bytes** gồm 65.000 diagnostics có nested fields và 100.000 input-fingerprint keys bị skip. Child process sampled peak RSS trong clean run khoảng **69,80 MiB**, dưới guard **192 MiB**. Không load toàn JSON; output whitelist <5 KB. Đây không phải đo trực tiếp manifest 596 MB trên Drive.
- Parquet fixture **100.000 rows**, tổng nội dung giải mã **409.600.000 bytes**, batch 128; child sampled peak RSS khoảng **95,88 MiB**, dưới guard **224 MiB** ở clean run. Toàn bộ content được decode rồi bỏ, không lưu vào SQLite hoặc public outputs.
- Peak child RSS được parent đo riêng bằng psutil, không chỉ dựa `ru_maxrss` delta có thể thừa hưởng high-water mark. Số này thuộc aggregator test, không phải RAM parser M2.
- Default budgets: batch 4.096 rows, decoded batch <=64 MiB, footer row-group uncompressed <=256 MiB, SQLite cache 8 MiB / DB budget 8 GiB, graph <=200.000 edges/version; precheck scratch >=8 GiB+64 MiB. Over-budget fail rõ, không skip metric rồi báo pass.

## Output và hướng dẫn vận hành

Internal snapshot: summary/distributions/dictionary/provenance + hai JSON/range, private audit và complete marker. Public handoff đúng 12 file; không có paper/version IDs, raw values hay paths. Summary/distributions deterministic khi input freeze giống nhau; provenance ghi code commit/dirty/module hashes/software và aggregator observations riêng.

Sau khi review code, người vận hành làm theo `docs/prepare-m2-report.md`:

1. Notebook Cell 1 chuẩn bị checkout riêng SSD, explicit reviewed SHA/ref; không switch shared Drive checkout.
2. Cell 2 kiểm remote/revision/dirty/module/dependencies trước import; thiếu module hoặc code đổi sau import phải dừng/restart.
3. Cell 3 xác minh original shortcut range đầu, bốn physical roots, authoritative assignments và downstream pins.
4. Cell 4 inventory stat-only. Cell 5 chỉ bật `RUN_PREFLIGHT`/`FROZEN_CONFIRMED` sau khi mọi writer dừng và snapshot đúng downstream.
5. Cell 6 review blockers/gaps/policy differences; không sửa artifacts để vượt check.
6. Cell 7 opt-in publish đích mới; Cell 8 xem summary/dictionary và lưu 12 public SHA256 expectations độc lập.
7. Cell 9 opt-in handoff đích mới, <=10 MB, review bytes/hashes/privacy trước chuyển repo báo cáo bằng task riêng.

Tất cả expensive actions/destination writes mặc định tắt. AUDIT/SNAPSHOT clear trước preflight, khi lỗi hoặc config stale. Không auto git pull/checkout/reset sau import. Notebook chưa được chạy trên Colab hoặc Drive thật.

## Blockers / giới hạn còn tồn tại

- **Real data acceptance pending:** chưa mount/đọc/hash bốn dataset thật. Không tạo summary “thật” từ inventory sizes, không nghiệm thu bằng synthetic fixtures.
- **M2 QC chưa xác minh:** không tìm thấy schema/protocol/receipt 120-case M2 parser QC trong repo. E1 manual/auto matching evidence không phải parsing QC. Cần receipt có dataset content binding, selection, denominator và protocol/rubric, được review riêng; accuracy hiện null.
- **Run provenance E2/E3 chưa có:** tool bind M2 member inputs với tracked release pins. Chưa có external training/prediction/evaluation receipts thật để kiểm từng run; các trường đó unavailable, không tái tạo receipt.
- **M1 hai source mới:** không thêm vào M2, không ép lineage giống M1 mới. Aggregate comparison không có paired version keys nên nguyên nhân lệch cohort chưa được kết luận.
- **Audit-dependent metrics unavailable:** hai audit thiếu; hai audit lớn present chưa verified. Deep audit có thiết kế/budget/expected receipt riêng là follow-up, không phải tự reparse.
- **Benchmark partial:** historical invocation elapsed có resume; coverage time có thể reused shards; process RSS không phải average/full-system RAM. Final full tree/disk peak và semantic accuracy chưa đo.
- **Memory scope:** test không thay thế real Colab RAM/I/O validation. ijson vẫn materialize một scalar token; một scalar nhiều GB hoặc corrupt/hostile footer chưa được chứng minh an toàn. Budget guards có trước row-group decode và sau batch allocation; format bất thường cần review riêng.
- **FUSE freeze:** receipts và hashes không chứng minh writer remote đã dừng; cần operator attestation. Shortcut physical identity còn phụ thuộc FUSE/UI confirmation.
- **CI remote pending:** chỉ thêm workflow, chưa push/tạo PR hoặc chạy GitHub Actions. Chưa có public M2 handoff hoặc M2 book build; đó là bước sau review và Colab thật.

Không có blocker triển khai local theo contract hỗ trợ. Các gap trên chặn tuyên bố full rubric compliance hoặc nghiệm thu bốn range thật, không được lấp bằng sửa frozen data hay chạy parser/crawler.

## Ghi chú nghiệm thu local cuối

Clean clone của `aad4126a7b06e416e0796dcccfded90571b5cfbb` có working tree sạch trước/sau kiểm thử; virtualenv thứ hai cài chỉ `requirements-m2-report.txt` từ đầu. Kết quả: **78 passed (29,83 s), exit 0**; regression mở rộng **504 passed, 608 subtests passed (33,39 s), exit 0**. Notebook outputs rỗng, mọi code cell compile và nbformat validate trong suite. Không có file parser/crawler/downstream đã track nào thay đổi so baseline; checksum/source-tree invariance trên synthetic inputs PASS.

Commit bàn giao tài liệu chỉ thêm báo cáo này, không thay module/test/dependency đã kiểm chứng. Branch giữ local, không push/merge. Các artifact thật và repository báo cáo không bị thao tác trong task.

## Review 7c2d001 — kết quả chỉnh sửa (02/12/2026)

Phần trước là lịch sử triển khai ban đầu. Commit sửa implementation: **`bce88219af1769d3fcbb320807234e5229349dfe`**. Commit tài liệu/notebook tiếp theo pin chính SHA này; SHA HEAD cuối xem lịch sử branch. Không sửa parser/crawler/downstream/configs/artifacts freeze, không chạy production parser và không merge.

- **P1-01:** JSON được load strict rồi duyệt keys/string values; numeric metrics giữ nguyên, kiểm finite/nonnegative riêng. Markdown dictionary dùng text policy riêng. Full publish/handoff giữ nguyên numeric lookalikes 2024.12345, 1234.5678, 2501.00001 và histogram 20.000 observations. Tests từ chối ID string/key, absolute path, email/token; handoff vẫn 12 file.
- **P2-01:** tách pha metadata/hash/binding/coverage khỏi scan_tables. Policy signatures và exact downstream lineage kiểm trước bất kỳ decode/SQLite graph scan nào. Policy error chứa mapping range→fingerprint cụ thể; rationale lưu private cùng exact ranges/fingerprints, public provenance ghi scope. Cell 4 opt-in stream whitelist metadata/software/counts/bindings/missing fields; mặc định vẫn stat-only. Cell 5 luôn reread/hash, không tin metadata cache. Các checksum/binding bắt buộc vẫn giữ nguyên, audit không đọc.
- **P2-02:** version_key_membership unavailable ở group và từng range. Kiểm graph chỉ chứng minh internal represented trees; sparse positive version labels hợp lệ, không dùng versions_total làm upper bound. Không có historical per-version receipt adapter hoặc bằng chứng exact keys trong task này; không tự tạo receipt hay suy root-only mapping.
- **P2-03:** complete scope bắt buộc manifest total == processed == assigned, không limit. Approved partial hiển thị unresolved_selected_papers riêng; không bù zero. read_only_m1 khi có phải true; absent giữ null.
- **P2-04:** Cell 1 pin exact SHA implementation trên; checkout độc lập. Cell 2 in Python, installed/loaded versions; sau pip install bắt buộc restart, phát hiện stale modules. CI matrix Python 3.12/3.14.7, push trigger cho branch và PR. Snapshot verify checksum tại final destination, handoff final hashes so marker; rename fallback dùng exclusively reserved directory, complete marker cuối, cleanup chỉ output của invocation. Tests cover fallback, existing target, final snapshot/handoff mutation và partial failures.

### Lệnh và kết quả local sau sửa

Virtualenv mới `/tmp/m2-review-clean-venv`, không system-site-packages; install network cần sandbox escalation, thành công exit 0. Môi trường Python **3.14.7**, PyArrow **23.0.1**, ijson **3.4.0.post0/yajl2_c**, pytest **9.0.2**, SQLite **3.53.2**.

```text
python -m venv /tmp/m2-review-clean-venv
/tmp/m2-review-clean-venv/bin/python -m pip install -r requirements-m2-report.txt
PYTHONPATH=src /tmp/m2-review-clean-venv/bin/python -m pytest tests/test_m2_report_*.py -q -s
# 101 passed in 33.61s; exit 0
PYTHONPATH=src /tmp/m2-report-clean-venv/bin/python -m pytest tests/test_parser_*.py tests/test_a1_gather.py tests/test_a2_*.py tests/test_a3_*.py tests/test_b1_*.py tests/test_b2_*.py tests/test_b3_*.py tests/test_b_publication.py -q
# 504 passed, 608 subtests passed in 34.09s; exit 0
/tmp/m2-review-clean-venv/bin/python -m compileall -q src/m2_report
# exit 0
# Notebook nbformat validation, empty outputs and code-cell compilation in suite; PASS.
git diff --check
# exit 0
```

### Chưa nghiệm thu production

Không có phiên Colab/Drive được kết nối trong task này: chưa chạy lightweight Cells 1–4 trên Drive, chưa chứng minh FUSE bằng tiny disposable synthetic output, chưa preflight/publish bốn range thật. Sau review, người vận hành kiểm tiny Drive publish/handoff ngoài frozen paths, rồi Cell 4 metadata/policy/binding; dừng để review trước expensive Cell 5, và dừng review kết quả trước Cell 7. Không blanket approve policy, không sửa manifest để vượt gate. Python 3.12 compatibility phải dựa CI smoke, không được gọi là actual Colab acceptance. QC, audit-dependent metrics, E2/E3 execution receipts, historical performance scope và M1 drift gaps vẫn giữ nguyên.

Remote PR/CI được theo dõi sau push; kết quả thực tế và URL được bàn giao trong phản hồi cuối, không suy PASS từ workflow definition. Không merge hoặc viết M2 book.
