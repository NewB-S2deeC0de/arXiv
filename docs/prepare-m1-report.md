# Chạy M1 report trên Google Colab với bốn range

Trạng thái: đã triển khai luồng kiểm tra offline; **chưa kiểm định bốn dataset thật**.
Không có thao tác commit/push, thay quyền Drive, crawl hay chỉnh dữ liệu gốc.

## Chuẩn bị

1. Mở `notebooks/prepare_m1_report.ipynb` trên Colab, chọn CPU. Vì branch chưa
   được push, upload notebook từ máy và upload code checkout hiện tại (ít nhất
   `src/`, `docs/` và metadata `.git` để ghi đúng provenance). Cách thuận
   tiện sau khi bạn tự commit/push: clone đúng branch/revision vào `/content/arXiv`.
   Notebook không tự pull, checkout hoặc reset. Không dùng checkout cũ thiếu helper.
2. Dừng mọi crawler/retry/export đang ghi vào bốn runtime. Không xóa lock/marker
   để lách kiểm tra. Nếu active_run.json còn tồn tại, xác minh phiên cũ đã dừng và
   chuẩn bị snapshot riêng bằng quy trình vận hành của crawler.
3. Chuẩn bị config/phân công gốc của cả bốn range và số ID nhóm được giao.
   Với hai range xuyên tháng, lấy giá trị thực `monthly_end_ids['2024-10']` và
   `monthly_end_ids['2024-11']`; không suy ngược từ giả thiết 5.000 ID.
4. Đảm bảo tài khoản Colab có quyền đọc hai shortcut và target. Nếu shortcut
   không resolve trong mount, mở Drive, xác minh quyền target rồi dùng đường dẫn
   mount target thật trong `RUNTIME_OVERRIDES`. Không dùng dịch vụ tải thay thế.

## Chạy từng cell theo thứ tự

- Cell 0: đọc contract và giới hạn.
- Cell 1: mount Drive. Đặt `PROJECT_ROOT` là thư mục dự án thật (MyDrive,
  Shared drives hoặc shortcut đã resolve), `CODE_ROOT` là checkout code,
  `DATASETS_ROOT` chứa bốn runtime. Đặt `REPORT_OUTPUT_ROOT` ngoài tất cả runtime,
  ví dụ một thư mục report mới mà bạn tự chọn. Không ghi đè dataset.
- Cell 2: nếu thiếu thư viện, bật `INSTALL_DEPENDENCIES=True` một lần. Chỉ cài
  pyarrow và PyYAML theo constraints của requirements hiện có. Xem commit,
  dirty-state và phiên bản in ra; dirty=True cần được lưu ý khi tái tạo.
- Cell 3: giữ đúng bốn key:

  | Key | Inclusive bounds |
  |---|---|
  | 2024-10_23025_to_2024-11_03798 | 2410.23025–2411.03798 |
  | 2024-11_18799_to_2024-12_03847 | 2411.18799–2412.03847 |
  | 2025-04_02523_to_2025-04_07522 | 2504.02523–2504.07522 |
  | 2025-05_05666_to_2025-05_10665 | 2505.05666–2505.10665 |

  Điền hai monthly bounds từ nguồn gốc. Điền `AUTHORITY` mô tả tài liệu/config
  đã đối chiếu (không chứa secret), `EXPECTED_TOTAL` theo phân công. Chỉ đặt
  20000 khi đã xác minh. Dùng `RUNTIME_OVERRIDES[key]` cho target mount khác.
- Cell 4: xem inventory manifest. Mọi candidate ở đây vẫn **chưa được xác thực**.
  Không chọn theo tên folder, kích thước hoặc Drive mtime.
- Cell 5: bật `RUN_AGGREGATION=True` để đọc checksum và bảng; bật
  `FROZEN_CONFIRMED=True` chỉ sau khi xác nhận dừng writer và đã xem snapshot cuối.
- Cell 6: xem từng lỗi, trạng thái discovery/metadata/source/reference và warning.
  Nhiều candidate hợp lệ hoặc có candidate lỗi sẽ dừng lựa chọn tự động.
  Sau khi đối chiếu snapshot cuối với config/completion/contributing runs, đặt
  `EXPORT_OVERRIDES[key]='tên-thư-mục-export'`, rồi chạy lại cells 3–6.
  Override vẫn phải vượt toàn bộ validation; các candidate khác chỉ inventory,
  được ghi not_validated và không được scan bảng/hash đầy đủ. Nếu export cuối hỏng, khôi phục bản
  frozen đúng từ backup; không chọn bản cũ chỉ vì bản đó đọc được.
- Cell 7: tạo per-range và combined qua module hiện có. Kết quả preflight được tái sử dụng
  chỉ khi cấu hình và frozen receipts còn khớp; manifest và checksum input vẫn
  được xác minh trước khi đánh dấu hoàn tất. Aggregate per-range được dùng lại
  cho combined thay vì tính hai lần. Có thể tốn I/O trên Drive; không
  đọc data/parsed, không scan storage. Không cần API key.
- Cell 8: kiểm tra complete marker, số liệu, denominator và metric dictionary.
  Đối chiếu tổng assigned với phân công; phân biệt assigned/exported/versions.
- Cell 9: mặc định không copy. Muốn tạo bundle để review, đặt một thư mục đích
  **chưa tồn tại** và `COPY_HANDOFF=True`. Xem kích thước, nội dung và cảnh báo
  trước khi tự chuyển sang repo report.

Output thành công: `<REPORT_OUTPUT_ROOT>/m1/<UTC-time>-<unique-id>/` gồm
summary.json, distributions.json, audit.json (nội bộ), provenance.json,
metric_dictionary.md, per_range/<key>/{summary,distributions}.json và complete.json.
Chỉ chấp nhận snapshot có complete.json và tất cả checksum readback đúng.
Snapshot cũ không bị ghi đè. Lỗi giữa lúc copy có thể để lại thư mục không có
marker: thư mục đó là **không hoàn tất**, không được dùng cho báo cáo.

## Handoff và acceptance

Bundle whitelist: `summary.json`, `distributions.json`, `provenance.json`,
`metric_dictionary.md`, `per_range/<key>/summary.json` và `distributions.json`.
Sau review, tự copy các file này vào `arXiv-report/data/m1/`; nếu đích đã có file,
review diff và chủ động quyết định thay thế. Không copy audit.json, complete.json,
raw exports, logs hay runtime. Helper không sửa repo report và không commit/push.
Handoff giới hạn tổng 10 MB và từ chối một số dấu hiệu đường dẫn/email/secret;
đây là lớp kiểm tra bổ sung, vẫn cần review bằng mắt trước khi công khai.

Chạy lại với input frozen giống nhau phải cho summary/distributions giống nhau;
provenance timestamp và tên snapshot khác là bình thường. Nếu log tài nguyên
không có, giữ null và ghi giới hạn, không tái dựng RAM/disk. API waits ở per-range
chỉ có số khi event coverage đầy đủ được chứng minh; summary tích lũy lịch sử
không được cộng lại hoặc lấy bản cuối làm số đúng. Thiếu bằng chứng trả null.
Không trừ wait để suy ra compute time; các trường effective luôn null.
Xem metric dictionary cho mapping rubric, công thức, đơn vị, sample counts và gaps.

Gate dữ liệu thật chỉ đóng sau khi người chạy xem audit của **đủ bốn range**,
xác nhận assignment/monthly bounds/export cuối, xem trạng thái thất bại còn lại,
chấp nhận các giới hạn đo hiệu năng và kiểm tra bundle. Code không chứng minh
rằng crawler từng lên lịch đủ mọi version chỉ từ export hiện tại. Không có
completed.json nào tự chứng minh crawl thành công 100%.

## Lỗi thường gặp

- Inaccessible/resolve error: sai thư mục hoặc shortcut target thiếu quyền; sửa
  mount/override, không đổi quyền tự động.
- Fingerprint/schema/checksum/counter mismatch: giữ nguyên dữ liệu gốc, kiểm tra
  config hoặc khôi phục frozen export đúng. Không sửa checksum để cho qua.
- Nonterminal/not_scheduled: snapshot chưa đủ điều kiện final. Hoàn tất quy trình
  crawler riêng hoặc xin quyết định rõ ràng cho báo cáo non-final (luồng này
  hiện chỉ chấp nhận final; không có nút bỏ qua).
- Runtime changed / active marker: dừng phiên ghi và chuẩn bị frozen snapshot.
- Runtime metrics changed since export: cần đúng bản metric của thời điểm export;
  không cộng phiên mới vào export cũ.
- Missing performance logs: được phép thiếu; xem run_ids_without_local_resources,
  rss_sampled_seconds và null, không coi unknown là zero. Xem thêm
  wall_time_measured_sessions và wall_time_missing_run_ids; mean thời gian trên
  assigned IDs là null nếu thiếu bất kỳ session wall time nào.

## Kiểm thử local không cần Drive

```bash
PYTHONPATH=src python -m pytest -q tests/test_report_preflight.py tests/test_m1_report.py tests/test_export.py tests/test_metrics.py
PYTHONPATH=src python -m pytest -q
```

`test_four_weighted_publication_reproducible` là mô phỏng local thay cho cell
Drive: bốn export synthetic có schema/checksum thật, preflight → per-range →
combined → publish/readback → handoff → chạy lại so sánh thống kê. Notebook được
kiểm tra JSON/nbformat và compile từng cell; chưa chạy kernel Colab dữ liệu thật.

## Theo dõi I/O và các sửa đổi sau review b9ed935

Cell preflight/publish in progress theo phase/file, không ước đoán ETA.
Candidate được chọn có validation_io.checksum_files, checksum_bytes và
elapsed_seconds đo trong phiên chạy. checksum_bytes là bytes được hash, không
phải phép đo tổng network/disk I/O hoặc cache của Drive. Measurement Drive thật
vẫn chờ người chạy. Override rõ ràng tránh scan candidate không được chọn;
notebook tái sử dụng preflight hợp lệ và kết quả per-range. Các lần hash cần để
kiểm tra tính toàn vẹn và readback được giữ lại.

not_found cho source/reference là terminal và được giữ nguyên. Snapshot
reference not_found dùng null count; snapshot succeeded rỗng dùng 0. Cả hai
vẫn nằm trong mẫu số coverage, không đổi not_found thành no_tex/succeeded.

Handoff chỉ chấp nhận đúng bốn thư mục per_range, mỗi thư mục đủ summary.json
và distributions.json đã có checksum trong complete.json. File lạ/symlink bị
chặn. Bytes được copy phải khớp checksum của marker; lỗi copy xóa đích mới
không hoàn tất, không ghi đè đích cũ. Vẫn review bundle trước khi công khai.


## Follow-up 5bc685e

Nếu dùng auto-selection và audit cache, publish sẽ đối chiếu lại inventory nhẹ
(tên thư mục export trực tiếp và target đã resolve). Candidate thêm/xóa/đổi target
sau preflight làm audit mất hiệu lực; chạy lại preflight và review lựa chọn.
Explicit override vẫn không scan nội dung các export không được chọn. Checksum
input và readback output tiếp tục bắt buộc.

Với receipt coverage khớp digest, wait event không phải JSON object hoặc có
elapsed_seconds/seconds âm, NaN, vô hạn hay không phải số sẽ cho unverified/null;
không nới điều kiện coverage để nhận các số liệu này. Discovery span cũng không
được suy từ log lỗi; run bị loại được ghi trong provenance. Quy tắc chặn số đo
RAM/source/wall time không hợp lệ vẫn giữ nguyên.

Acceptance dữ liệu thật vẫn cần chạy Colab với cả bốn export được chọn rõ ràng,
monthly bounds có nguồn xác minh và writer đã dừng. Kiểm tra status totals,
weighted means, historical waits null, checksum complete.json và đúng 12 file
handoff (4 top-level + 2 cho mỗi range). Ghi validation_io và progress thực tế;
không suy ETA hay tốc độ Drive từ các test synthetic trên máy local.
