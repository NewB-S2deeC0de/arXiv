# Chuẩn bị dữ liệu báo cáo M2 (read-only)

Task này thuộc repo **arXiv**, branch `feat/prepare-m2-report`, base `c1a6ca04b51e5e40eb74d9e9437dbc300a1e6540`. Chưa viết trang M2 trong arXiv-report. Không chạy crawler/parser, sửa artifact freeze hay cập nhật M3/E1/E2/E3. Notebook Colab thật chỉ chạy sau review; tests synthetic không nghiệm thu bốn dataset thật.

## Nguồn và quyết định

Đã đọc rubric tại https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/parsing/ ngày **02/12/2026**, đặc biệt Report Requirements, Requirement và Standardization/Deduplication. Mapping metric/nguồn/mẫu số/scope/gaps ở [m2-metric-dictionary.md](m2-metric-dictionary.md). Đã đối chiếu docs/parsing, C1/C2/C3, A1/A2/A3, standardization, parse_colab, M1 reporter revision 768f065 và downstream release/group_tools/groundtruth/model/E3 config.

Package `src/m2_report/` tách khỏi `parser` vì `parser.__init__` import pipeline. Report code không import parser/crawler/standardization/matching, không đọc raw source, không lấy credentials và không có network side effect. Contract schemas được chép đúng baseline và có regression test so với contract thật; pipeline hiện có không bị thay đổi.

## Input và evidence

Bốn range production đúng assignment, 5.000 paper/range; inclusive monthly bounds 2024-10=24.226 và 2024-11=19.951. Số version và parser papers lấy từ coverage/Parquet, không gán từ M1.

- Range đầu: `<PROJECT_ROOT>/<range đầu>/parsed`, shortcut gốc; **không dùng** `datasets/<range đầu>/parsed` là recovery M1 report-only.
- Ba range sau: `<PROJECT_ROOT>/datasets/<range>/parsed`.
- Có explicit parsed-root overrides. Kiểm tra resolved roots khác nhau, không alias/nested; người vận hành phải xác nhận physical shortcut targets nếu FUSE không expose được identity.
- Audit thiếu ở range 2024-11→2024-12 và 2025-05 là gap riêng. Audit present cũng chỉ `not_checked`: inventory/preflight mặc định không load/copy/hash hơn 30 GB. Không cần `_parts` để kiểm chứng ba bảng cuối.
- Required: manifest, elements/hierarchy/bibtex Parquet và coverage. Manifest schema 1/parser 1.0.0 là adapter đã đối chiếu; unknown schema/policy fail closed, không fallback whole JSON.
- `manifest.outputs` keys là `elements`, `hierarchy`, `bibtex`, `coverage.csv`, không giả định tất cả là filename.
- Core SHA/size/footer/decode/schema/counters/graph được kiểm tra độc lập. Nếu table manifest thiếu binding, chỉ chấp nhận alternate exact hash từ member manifest/tables đã pin độc lập; coverage vẫn phải manifest-bound.
- Optional checkpoint/errors được hash, không dùng để thay final tables. Chỉ gọi verified khi có expected receipt; không parse/load checkpoint hoặc logs lớn để suy metric.

## M3 lineage, QC và M1 drift

`config/matching-e3-corpus.json` hiện track exact SHA của `M2/{manifest.json,elements.parquet,hierarchy.parquet,bibtex.parquet}` theo bốn member của release E1/E3. Tool tự match **duy nhất bằng cả bốn hash**, không suy member từ tên người/range. Hash mismatch chặn preflight/publish và chặn tuyên bố cùng downstream snapshot; người vận hành xử lý riêng, không chọn bản khác âm thầm. Thiếu pin receipt có thể aggregate core nhưng lineage phải unavailable. Notebook production mặc định dùng pin config đã track, không mặc định tắt check.

Đây là xác nhận **member inputs đã pin**, không phải xác nhận một run E2/E3 hoàn tất. Training receipt trong `matching.model` bind release/input hashes; prediction/E3 verification dùng chuỗi receipt riêng trong `matching.release`. Các run receipts thật không có trong task này nên để unavailable. Không tái tạo chúng. Dataset M3 merged tables có hash khác member inputs; không lấy merged hash so trực tiếp với từng range.

Không tìm thấy M2 parsing QC 120-case receipt/protocol được định nghĩa trong repo; E1 manual/auto matching evidence không phải QC parser. QC accuracy giữ null. Người vận hành cần cung cấp receipt đã review gồm schema, dataset content hashes, sampling/selection, denominator, protocol/rubric và kết quả. Tool không tự chấp nhận một JSON mang tên QC làm accuracy evidence.

Hai source Plain TeX thêm sau M2/E1 không được chèn vào parsed snapshot. Optional `M1_SUMMARY_RECEIPT=(path, expected_sha256)` chỉ so aggregate cohorts đã pin, không chứng minh nguyên nhân/version-level drift. Fingerprint sorted paper IDs không bind bytes source; không ép fingerprint M2 khớp M1 mới. Cần paired version-key evidence mới được quy lệch cho hai source đó.

## Notebook từng cell

Mở `notebooks/prepare_m2_report.ipynb`, chọn CPU. Dùng checkout riêng SSD; không switch shared Drive checkout.

1. Cell 0 đọc safety. Cell 1 mount Drive, sửa PROJECT_ROOT/CODE_ROOT/OUTPUT_PARENT và explicit pinned ref/SHA. Clone chỉ khi destination chưa tồn tại và `CREATE_CODE_CHECKOUT=True`; token không nhúng trong URL. Chưa push branch thì người dùng upload checkout đã review hoặc chờ merge/push theo quyết định riêng.
2. Cell 2 kiểm tra origin, actual SHA, expected revision, dirty và file module **trước import**. Opt-in install `requirements-m2-report.txt`; dùng PyArrow 23.0.1, ijson 3.4.0.post0 backend yajl2_c đã kiểm thử. Missing/wrong module/ref/dirty mặc định fail. Sau import không auto git operations; đổi code cần restart kernel/checkout mới.
3. Cell 3 dùng authoritative assignments và explicit roots. Không sửa notebook logic để chuyển ref; chỉ đổi config. Policy fingerprints khác nhau cần scoped review `{fingerprint:rationale}`; không bypass incompatible parser/schema/include_partial. `approved_partial` là API riêng cho report scope được phê duyệt, notebook production không tự bật.
4. Cell 4 stat-only inventory: private root paths, sizes, not_present/not_checked, tổng present bytes; chưa gọi verified.
5. Cell 5 mặc định `RUN_PREFLIGHT=False`, `FROZEN_CONFIRMED=False`. Chỉ bật sau khi parser/writer đã dừng và snapshot downstream đúng. AUDIT/SNAPSHOT clear trước mỗi attempt. Preflight hash+decode/core joins; output chỉ in progress range/phase, không raw text. Khi lỗi, không có valid cached audit để publish.
6. Cell 6 review blockers, core/lineage/audit/QC/resource scopes. Config token thay đổi làm audit stale; re-run preflight. Receipt mutation trước/sau hash/scan bị chặn; FUSE receipts không phải cryptographic freeze hoặc bằng chứng remote writer không tồn tại.
7. Cell 7 `PUBLISH_SNAPSHOT=False`. Bật để tạo snapshot mới, không overwrite; rehash input và bind exact validated result. Staging riêng, checksum/readback, `complete.json` cuối rồi atomic rename vào destination mới.
8. Cell 8 xem aggregate summary và dictionary; missing giữ null, measured zero giữ zero.
9. Cell 9 `COPY_HANDOFF=False`, đích mới `<PROJECT_ROOT>/m2-report-handoff`, tối đa 10 MB. Verify complete marker, whitelist, privacy và copy/readback hashes. Handoff không có private audit, checkpoint, logs, manifest, raw values hoặc paper/version IDs.

## Memory / I/O budget

Manifest 596 MB đọc bằng `ijson.parse` events, không dùng `json.load/read_text` hoặc `items` toàn map. Chỉ giữ fixed whitelist scalar, bounded critical-key sets và diagnostic counts; skip materialization các subtree errors/warnings/input_fingerprints. Raw manifest hash theo block 1 MiB. ijson vẫn phải cấp phát một scalar token nếu input có scalar cực lớn; format có một token nhiều GB chưa được chứng minh an toàn và không thuộc dataset contract đã thấy. Unknown formats cần review/budget riêng.

Parquet được decode **mọi cột** để bắt hỏng page, batch mặc định 4.096 rows; check decoded batch <=64 MiB; footer row-group uncompressed size phải <=256 MiB trước decode. Chỉ projected IDs/kind/field availability được chuyển sang Python; không giữ content trong SQLite. SQLite cache 8 MiB, `temp_store=FILE`, global uniqueness/joins trên SSD; default DB budget 8 GiB, graph tối đa 200.000 edges/version. Cần ít nhất 8 GiB+64 MiB free scratch (với default); precheck không bảo đảm mọi dataset sẽ vừa 8 GiB. Quá budget fail rõ ràng, không tự bỏ graph/giả success. Giant single Arrow value/batch có thể tăng transient memory trước budget check, nên real Colab RSS vẫn cần quan sát.

Graph mỗi version kiểm root semantics C2: root document không xuất hiện như child; root unique per represented version, non-root shared qua versions hợp lệ. Dangling/cross-paper/duplicate edges/multiple parents/cycle bị chặn. Root-only document không có edge để gán version độc lập: count được kiểm bằng parsed count, attribution ghi gap.

Không stage/copy dataset mặc định. SQLite temp dùng TemporaryDirectory ngoài inputs; chỉ cleanup temp do tool tạo. Không scan `_parts`/raw tree/audit để lấy final storage. Performance của aggregator (`elapsed_seconds`, ending RSS) được ghi riêng, không coi là benchmark parser.

## Test local / CI

Tạo virtualenv riêng và chạy từ repo root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-m2-report.txt
PYTHONPATH=src python -m pytest tests/test_m2_report_*.py -q -s
PYTHONPATH=src python -m pytest tests/test_parser_*.py tests/test_a1_gather.py tests/test_a2_*.py tests/test_a3_*.py tests/test_b1_*.py tests/test_b2_*.py tests/test_b3_*.py tests/test_b_publication.py -q
```

Test fixtures tự ghi synthetic frozen tables, không gọi parser để tạo report input. Parser regression suite chỉ chạy synthetic test fixtures theo kiểm thử có sẵn, không chạy trên Drive/corpus thật. CI không Drive credentials, không real dataset. Notebook outputs rỗng và code cells compile/nbformat validate.

Public snapshot whitelist **12 files**: `summary.json`, `distributions.json`, `metric_dictionary.md`, `provenance.json`, `per_range/<4 keys>/{summary,distributions}.json`. Internal snapshot thêm `audit.json` (private) và `complete.json`; không handoff hai file này. Summary/distributions deterministic với cùng frozen inputs; provenance có thời gian/RSS aggregator và actual code SHA/dirty để phân biệt run.

Sau review/merge và Colab preflight thật: người vận hành review cả bốn range, mismatch/gaps, checksum complete marker và handoff, rồi giao task riêng để tạo M2 pages/executable figures ở arXiv-report. Không tự đồng bộ lại M1/M3 hoặc tuyên bố compliance khi còn missing QC/benchmark/audit evidence.

## Review fixes after 7c2d001

Cell 4 remains stat-only by default. Opt in `INSPECT_MANIFESTS` to stream the safe scalar whitelist (including software, policies, counts, bindings and missing fields). This is private metadata inspection, not an acceptance receipt. Cell 5 always rereads/hashes inputs: all schema/policy signatures and exact downstream hashes are gated before any `scan_tables` call. Policy failure includes the exact range-to-fingerprint map. Review each implementation difference before supplying rationales; the private audit and public provenance bind the reviewed fingerprints to ranges. Metadata from a previous Cell 4 run is never trusted for publication.

Complete scope requires manifest total == processed == assigned and no limit. Approved partial scope exposes unresolved selected-paper count; it does not infer missing records or pad zeros. `read_only_m1` absent is unknown; when supplied it must be true. Version-key membership is unavailable: graphs prove internal represented-tree structure only, not historical version labels. Sparse positive labels are permitted; root-only mappings are never guessed. No independently bound historical per-version receipt adapter is supplied.

Use an exact independently reviewed 40-character SHA from the fix report in Cell 1; the shipped placeholder fails closed. After installing locked dependencies, restart the runtime before import. Cell 2 prints Python and installed/loaded dependency versions and rejects stale loaded modules. CI now includes Python 3.12 and 3.14.7 with the locked PyArrow/ijson backend. A CI result is not evidence of the current Colab runtime: inspect that runtime before a real scan; do not upgrade unrelated Colab packages.

Publication verifies checksums again at the final destination. If rename fails, it copies only into the directory exclusively reserved by this invocation, writes complete.json last, and verifies readback; failure removes only that owned output. Handoff also verifies final hashes against independent snapshot expectations. Drive FUSE behavior is not established by POSIX tests: after code review, run a tiny disposable synthetic publish/handoff on Drive outside frozen roots, confirm readback/no-overwrite/cleanup, then review Cell 1–4 metadata before expensive production preflight. No production acceptance is claimed here.
