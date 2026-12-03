# Milestone 1 arXiv crawler

[Milestone 3 evaluation and Hugging Face publishing](docs/matching-e3.md)

M2 A1–A3 implementation: `src/parser/gather.py`, `hierarchy.py`, `leaves.py`.

Python >=3.11, Colab CPU; inclusive range `2504.02523`–`2504.07522`.
Metadata và source arXiv dùng chung scheduler nối tiếp; S2 có limiter riêng.
Mỗi request tối đa ba attempts, gồm cả 429; source validation dùng cùng budget.
Cooldown và attempts được lưu trước khi tiếp tục. Không tự retry failed khi resume.

## Kiến trúc references theo version

References mới truy vấn URL arXiv vN, lưu riêng từng version; snapshot v0 giữ nguyên.
Chưa kiểm chứng rằng S2 trả bibliography lịch sử tương ứng từng version.
S2 chạy bốn lượt `POST /paper/batch`, tối đa 100 version mỗi request. Chỉ
snapshot có `len(references) == referenceCount` mới hoàn tất; mục thiếu chuyển
sang lượt kế tiếp. Sau lượt 4, crawler dùng endpoint references có pagination
riêng cho từng version. Lỗi toàn batch giảm cap `100→75→50→25`; 429 vẫn theo
`Retry-After` và không làm giảm cap.

## Kết quả smoke do người dùng cung cấp (bản paper-level cũ)

Bản đầu đã chạy 10 ID trên Colab: discovery 10, version metadata 14,
reference snapshots 10, source thành công 7 và thất bại 7.
Hai source thất bại do HTTP 429. Năm archive còn lại được người dùng kiểm tra:
`gzip.open()` đọc đến cuối đều báo EOFError (thiếu end-of-stream marker).
Đã xác nhận archive bị cắt; chưa xác định tầng gây cắt (server/network/Colab).
API key Semantic Scholar không thay đổi rate limit arXiv.

Bản cập nhật phân biệt `payload_gzip_truncated`, `payload_invalid_gzip`,
`payload_invalid_tar`, `transport_ReadTimeout` và các mã lỗi khác; lưu response
metadata cùng số bytes, checksum, content type/encoding/length. Không đánh dấu
archive hỏng là complete/no_tex. Chưa chạy live smoke cho bản cập nhật.

## Cài và kiểm thử offline

```bash
python -m pip install -r src/requirements.txt
PYTHONPATH=src python -m pytest -q
```

Dependency ranges chưa khóa theo Colab vì chưa thu thập package snapshot từ
smoke bản cập nhật. Mỗi run tự lưu phiên bản package trong environment.json.

## Dữ liệu và tương thích với bản đầu

Giải thích chi tiết từng file: [docs/runtime-files.md](docs/runtime-files.md).

- `runtime/progress/jobs.csv`: snapshot progress; `jobs.journal.jsonl` giữ các
  cập nhật mới hơn snapshot. Resume dùng cả hai, giữ tương thích dữ liệu cũ.
  Không xóa/sửa tay journal hoặc hạ code về bản không đọc journal.
- `papers.csv`, `versions.csv`: snapshots theo schema đặc tả, tạo tự động từ
  ledger khi checkpoint. `status_counts()` đếm references theo version, không cộng
  page rows; `legacy_references` tách các snapshot v0 cũ. Đây là lựa chọn tương thích: ledger giữ lịch sử retry chi tiết,
  hai snapshots là view tái tạo được, không phải ba nguồn trạng thái độc lập.
- `services.json`: cooldown và rolling-window S2 tồn tại qua restart.
- Kết quả chỉ hợp lệ khi marker/checksum khớp. Legacy marker vẫn được đọc;
  marker mới thêm UTC captured_at, run_id và số byte.
- `reference-staging/`: raw pages có checksum/fingerprint để resume giữa trang.
- `data/reference-batches/pass-N/`: raw batch response S2 và receipt checksum;
  snapshot version lưu provenance trỏ về batch/index tương ứng.
- `history/`: kết quả cũ được giữ khi chủ động refresh.
- `metrics/<run_id>/`: environment, samples RAM/disk, paper elapsed và summary.
- `logs/<run_id>/events.jsonl`: request, retry, wait heartbeat, commit, recovery.
- `exports/<export_id>/`: Parquet, paper/version metrics CSV, run metrics,
  reference conflict audit và manifest checksums/fingerprints.

Mọi project path là tương đối với root đang làm việc. CSV UTF-8 dùng quoting;
ô trống biểu thị thiếu dữ liệu. Dates thiếu giữ null, không suy ngày từ year.
RAM trung bình có trọng số thời gian; peak RAM/disk là peak quan sát được,
sampling có thể bỏ lỡ spike. Các metrics cũ chưa đo không được dựng lại giả.

## Cập nhật Colab đang có dữ liệu

1. Push bản code cập nhật lên GitHub, rồi mở `notebooks/crawl_colab.ipynb`.
2. Chọn CPU, mount Drive bằng giao diện Files → Mount Drive.
3. Chọn đúng project root đã dùng ở smoke cũ. Không tạo runtime mới.
4. Chạy cell clone/pull và cài dependency. Nếu đã import crawler trước khi pull,
   restart runtime, mount Drive lại rồi chạy lại các cell để dùng code mới.
5. Giữ secret `SEMANTIC_SCHOLAR_API_KEY` trong Colab Secrets, bật Notebook access.
   Cell authentication chỉ in `key` hoặc `anonymous`. Không dán key vào code.
6. Chạy status/diagnostics. `diagnose_sources(config)` chỉ đọc file tạm, không gọi API.
7. Bật cell scratch SSD, rồi bật `RUN_SMOKE=True` tại cell smoke 10 ID.
   Smoke resume các version của 10 ID đầu; references v0 cũ không thay thế vN.
8. Đặt lại toggle False, chạy Status; kiểm tra references version và lỗi 429.
9. Stop một lần, chờ drain worker rồi resume smoke; chỉ bật takeover khi runtime
   cũ đã dừng và còn active marker. Không reset attempts/cooldown.
10. Khi smoke đạt, chọn một cell toàn range, arXiv-only hoặc S2-only. Failed jobs
    cần chủ động retry bằng CLI, không tự được chạy lại khi resume.

Config mẫu yêu cầu key (`allow_anonymous_s2: false`). Chỉ thử anonymous khi chủ động
bật `execution.allow_anonymous_s2: true`; không dùng cấu hình đó cho full crawl.
Env `SEMANTIC_SCHOLAR_API_KEY` ưu tiên hơn Secrets. 401/403 dừng dịch vụ tương ứng,
không tự hạ xuống anonymous. Anonymous pacing là chính sách bảo thủ của dự án.

## CLI từ project root

```bash
PYTHONPATH=src python -m crawler.cli init
PYTHONPATH=src python -m crawler.cli run --limit 10
PYTHONPATH=src python -m crawler.cli status
PYTHONPATH=src python -m crawler.cli diagnose
PYTHONPATH=src python -m crawler.cli retry-failed --limit 10 --stages arxiv
PYTHONPATH=src python -m crawler.cli resume --limit 10 --stages arxiv
PYTHONPATH=src python -m crawler.cli export --run-id export-001
```

CLI `retry-failed` chỉ reset failed stages của service được chọn, không gọi mạng.
Notebook chạy toàn range qua quy trình 2 giai đoạn tự động tại cell 5: tự động chạy Discovery trước (~5 phút) rồi cào song song arXiv + S2. CLI hỗ trợ chạy toàn range hoặc từng stage riêng (`discovery`, `arxiv`, `s2`).
Chế độ `discovery` quét nhanh Atom XML toàn bộ ID (50 ID / request, ~5 phút) để xác định phiên bản và khởi tạo version jobs trước khi chạy S2 hoặc Source.
Khi bị ngắt phiên đột ngột trên Drive/Colab gây lệch sequence giữa journal và snapshot (`jobs.csv.json`), dùng tiện ích `repair_journal_sequence` (hoặc cell sửa đồng bộ trong notebook) để tự động cân chỉnh lại sequence an toàn.
`recheck-not-found` riêng cho not_found.
`refresh-discovery --limit 10` và `refresh-references --limit 10` mở snapshot mới,
giữ history; không tự refresh khi resume. `run`/`resume` không có `--limit` chọn
cả 5.000 ID. Notebook smoke luôn truyền 10; không auto chạy full range.

Các lệnh mutation/export dùng chung local lock và active marker. Local lock
không phải distributed lock trên Drive: chỉ một notebook/process ghi dataset.
Redirect chỉ được theo trên cùng HTTPS service host và vẫn đi qua pacing/budget;
redirect sang host khác ghi `redirect_disallowed`, không âm thầm dùng main site.

## API và phạm vi

- https://info.arxiv.org/help/api/user-manual.html
- https://info.arxiv.org/help/api/tou.html
- https://info.arxiv.org/help/mimetypes.html
- https://api.semanticscholar.org/api-docs/graphs
- https://www.python-httpx.org/quickstart/

Code repo và Drive runtime độc lập. Sau khi export snapshot M1, chuẩn bị số liệu
báo cáo bằng lệnh sau từ repo code cho một range:

```bash
PYTHONPATH=src python -m crawler.m1_report \
  --export runtime/exports/<export_id> --runtime runtime \
  --output ../m1-report/book/data
```

Nếu hai thành viên cào hai range riêng, giữ nguyên hai runtime và export từng
runtime bằng config tương ứng. Ghép hai export bằng:

```bash
PYTHONPATH=src python -m crawler.m1_report \
  --part runtime/exports/m1-own runtime \
  --part runtime_Hiếu/exports/m1-hieu runtime_Hiếu \
  --output ../m1-report/book/data
```

Lệnh kiểm tra checksum, ID được giao không giao nhau và run ID không trùng;
không ghép trực tiếp progress hoặc data. Xem hướng dẫn đầy đủ trong README của
repo báo cáo.

Jupyter Book nằm trong repo báo cáo riêng. Parsing và matching thuộc các
milestone sau.

## Discovery batching

`network.discovery_batch_size` mặc định 50 (1–50), giới hạn thêm bởi
`execution.queue_capacity`. Pipeline luân phiên một batch discovery và một
version stage; metadata riêng từng version và source vẫn qua cùng scheduler.
Batch chỉ gom các ID đang pending/running có cùng cycle-attempt count. Mỗi
request tiêu thụ một attempt của từng ID tham gia, checkpoint cả nhóm một lần
trước khi gửi; không reset attempts khi chia/gom batch hoặc restart. Nhóm có
attempts khác nhau được xử lý riêng để mỗi ID giữ tối đa ba attempts/chu kỳ.

Atom error, ID ngoài batch, duplicate hoặc response có totalResults không khớp
không được biến thành not_found. Raw response và request ID list được lưu với
mỗi discovery result. Recovery tái tạo version rows từ marker nếu runtime chết
trước terminal checkpoint. Metrics ghi danh sách jobs của batch, chỉ cộng thời
gian request một lần.

`papers.csv`/`versions.csv` là views có thể trễ tối đa 49 terminal mutations;
Progress journal vẫn checkpoint mỗi request hoặc terminal batch; `jobs.csv`
được compact cùng các view theo đợt và lúc kết thúc/reconcile. Dùng CLI status hoặc
`status_counts()` khi đang chạy. Views được flush ở cuối phiên và reconcile.

Notebook duy nhất `crawl_colab.ipynb` có smoke 10 ID và cell toàn range,
mặc định `RUN_FULL_RANGE=False`. Muốn dùng SSD, notebook tạo
project path tương đối `scratch` là symlink đến thư mục tạm do hệ điều hành cấp;
config/log không lưu mount path hoặc đường dẫn SSD tuyệt đối. Khi runtime reset,
link hỏng được tạo lại, staging dở tải lại từ đầu, kết quả complete nằm trên Drive.
Sau cập nhật code cần restart kernel trước khi import lại crawler. Chỉ bật
`RUN_FULL_RANGE=True` sau khi smoke mới và interrupt/resume đã đạt.

## Tối ưu thời gian và I/O

- `network.metadata_batch_size: 50` gom các versioned ID còn cùng budget. Mapping
  theo chính xác `IDvN`, không dùng base ID làm khóa metadata phiên bản. Giá trị
  có thể hạ xuống 1 để kiểm chứng endpoint khi smoke. Source vẫn tải riêng.
- Full reconcile/checksum chỉ chạy lúc bắt đầu/resume. Trong phiên, mỗi result
  vừa publish được checksum/readback và cập nhật progress riêng; không quét lại
  toàn dataset sau mỗi metadata request.
- `jobs.journal.jsonl` append các row thay đổi, hash chain và fsync/readback trước
  request. CSV đầy đủ được compact mỗi đợt view (50 terminal mutations) và cuối
  phiên. Dòng cuối journal thiếu newline do crash bị bỏ qua; checksum/sequence
  sai ở record hoàn chỉnh làm dừng recovery. Backup CSV replay journal để giữ
  attempts mới hơn. Journal được giữ nguyên để backup cũ còn phục hồi được.
- Migrate tự động: snapshot jobs.csv cũ vẫn đọc được; journal mới được tạo khi
  có mutation. Khi sao lưu/chuyển dataset, phải mang cả thư mục progress. Không
  chạy bản crawler cũ trên dataset đã có journal vì bản cũ không đọc delta.
- Disk metrics khởi tạo không quét dataset, chỉ cập nhật file/subtree được quan sát
  (paper, progress và staging), không rglob toàn Drive ở mỗi request/sample.
  `disk_measurement_scope=session_touched_paths`: có thể gồm file cũ trong subtree
  được chạm tới; không phải tổng dataset hay số byte vừa tải.
  `metrics.reconcile_disk()` trả riêng tổng đo toàn bộ, không đổi bộ đếm phiên.
  Staging thành công được xóa sau publish, staging thất bại giữ để chẩn đoán.
- RAM/disk metrics vẫn là mẫu quan sát, không bảo đảm bắt được spike giữa hai
  mẫu. Các file nguồn cuối vẫn giữ cấu trúc TeX/Bib trên Drive; chưa đổi sang
  định dạng archive để tránh thay đổi hợp đồng dữ liệu. Vì vậy I/O nhiều file
  nhỏ và quota Drive vẫn cần được quan sát trong smoke dài hơn.

Ước lượng: nếu có 7.000 phiên bản và hai nhánh metadata gom được đầy batch,
khoảng nghỉ arXiv riêng cho 100 discovery + 140 metadata + 7.000 source requests
là khoảng 6 giờ. Đây chỉ là phép tính theo request count, chưa gồm tải/giải nén,
Drive publish, retry/cooldown hoặc thời gian mất do runtime reset. Không cam kết
xong trong một phiên Colab. Chưa có benchmark Colab thật cho bản tối ưu này.

Journal fsync file và đọc lại trước request; khi tạo journal còn thử fsync directory.
Nếu Drive/FUSE báo không hỗ trợ directory fsync, event `request_start` ghi
`journal_directory_sync=false`. Đây là checkpoint best-effort theo filesystem,
không cam kết độ bền như đĩa local khi mất điện/hỏng mount.

## Đổi range đầu vào trong Colab

Sửa `config/crawler.yaml` trong repo; bản clone trên Drive là
`code/config/crawler.yaml`. Ví dụ range hiện tại:

```yaml
range:
  start_month: '2025-04'
  start_id: 2523
  end_month: '2025-04'
  end_id: 7522
```

Nó sinh `2504.02523` đến `2504.07522`, inclusive: 5.000 ID. Thay tháng bằng
chuỗi `YYYY-MM` và thay số thứ tự bằng integer, không cần tự thêm số 0 đầu.
Hỗ trợ cùng tháng hoặc xuyên tháng/năm. Đây là tháng của arXiv ID, không phải
bộ lọc ngày/giờ published hoặc updated. Với range xuyên tháng, phải cung cấp
`monthly_end_ids` cho tháng đầu và từng tháng trung gian vì số thứ tự reset mỗi
tháng. Không mặc định tháng nào cũng có 99.999 bài.

Ví dụ minh họa cơ chế (giả sử tháng đầu đã được xác nhận kết thúc ở serial 10;
đây không phải số bài thật của tháng 2025-04):

```yaml
range:
  start_month: '2025-04'
  start_id: 8
  end_month: '2025-05'
  end_id: 3
  monthly_end_ids:
    '2025-04': 10
```

Kết quả: `2504.00008`–`2504.00010`, rồi `2505.00001`–`2505.00003` (6 ID).
Nếu có tháng trung gian, thêm mỗi tháng với serial cuối đã xác nhận. Tháng cuối
không cần mapping: nó kết thúc tại end_id. Mapping chỉ khai báo giới hạn; code
không tự tra API để chứng minh ID tồn tại. Dùng giới hạn theo đề/phân công hoặc
nguồn đã xác nhận của nhóm, không chép số minh họa vào range thực tế.

Range cùng tháng hiện tại không cần monthly_end_ids và giữ nguyên 5.000 ID.

Sau khi sửa YAML, chạy lại cell `load_config` và cell scratch nếu dùng SSD.
Notebook in ID đầu/cuối và tổng số để kiểm tra. Smoke vẫn giới hạn 10 ID đầu;
cell toàn range dùng `limit=None` theo range mới, không hardcode 5.000.

Nếu là dataset/range mới độc lập, dùng persistent root tương đối khác, ví dụ:

```yaml
paths:
  persistent_root: runtime_2505_sample
  scratch_root: runtime_2505_sample/temp
```

Không dùng cùng progress cho hai dataset độc lập: code hiện upsert ID mới,
không tự xóa ID cũ, nên status/export sẽ gồm cả các ID đã tồn tại trong root đó.
Nếu đang resume dataset hiện tại, giữ nguyên persistent_root và range.
Nên sửa cấu hình trong repo rồi commit/push để lần git pull sau không xung đột
với YAML sửa riêng trong bản clone trên Drive.

`notebooks/5000_crawl.ipynb` đã được thay bằng cell toàn range trong
`notebooks/crawl_colab.ipynb`; chỉ cần duy trì một notebook.

Dừng crawler và đợi worker ghi xong trước khi cập nhật code; giữ backup runtime
và không xóa journal hoặc services.json khi resume.

### Resume và xác minh riêng

Resume chỉ phục hồi job pending/running đã tiêu hao lượt thử trong phạm vi
được chọn; không checksum lại toàn bộ kết quả thành công. Dữ liệu cũ giữ nguyên
trạng thái. Kết quả mới có `verification.json` sau khi
publish thành công, đối chiếu kích thước file và lưu mã băm chuẩn vào manifest.
Quá trình commit không đọc ngược lại toàn bộ file qua Drive FUSE để tối ưu hóa thời gian I/O.

`TAKEOVER_STALE` mặc định False. Chỉ bật sau lỗi dấu khóa cũ khi đã dừng/restart
runtime cũ và chắc chắn không có runtime khác ghi dataset. Đóng tab hay mất
kết nối không đủ xác nhận. Takeover không dừng tiến trình khác; đổi về False
sau lần tiếp quản. Không xóa journal/cooldown để vượt lỗi.

Khởi động đọc snapshot/journal nhưng không quét baseline dung lượng. Các thao
tác đọc/ghi Drive khác vẫn có thể chậm. Các summary cũ có baseline toàn dataset
không được so sánh trực tiếp với disk peak mới có phạm vi session_touched_paths.

### Export M1 schema v3 và định dạng source

`papers.parquet` chỉ chứa publication trong range có discovery succeeded và
normalized metadata kiểm tra được checksum. ID pending/failed/not_found vẫn
có trong `paper_metrics.csv`, cùng cột `metadata_exported`; không đếm số ID
được giao như số publication thành công. Manifest có `assigned_ids`,
`missing_metadata`, `schema_version=3` và phạm vi kiểm tra toàn vẹn. Export cũ
không bị sửa; tạo run-id mới để xuất lại.

Venue được bổ sung từ `citedPaper.venue` trong các snapshot references S2 đã
lưu trong range, ghép bằng đúng ref_arxiv_id. `venue_source` ghi nguồn; giá trị
mâu thuẫn giữ null và được liệt kê trong `venue_conflicts` của manifest. Không
suy đoán venue từ DOI/journal_ref, không gọi thêm API. Vì vậy paper chưa được
nhắc tới trong các snapshot có thể vẫn thiếu venue. Metadata arXiv raw được
giữ nguyên; enrichment chỉ diễn ra lúc export, áp dụng cả dữ liệu cũ.

Export kiểm tra checksum các JSON thực sự sử dụng và cache trong một lần
chạy, không đọc lại mọi file TeX/Bib. `ref_submission_date` có
nguồn S2 publicationDate, không khẳng định là ngày nộp arXiv. Reference snapshot
truy vấn theo URL vN; việc S2 trả đúng bibliography lịch sử từng version chưa
được xác minh. Legacy v0 vẫn giữ riêng.

DOCX độc lập được nhận diện qua cấu trúc OOXML, XML và CRC của ZIP, giữ các
giới hạn kích thước; hợp lệ thì no_tex với inventory. HTML/ZIP không nhận diện
được và payload hỏng vẫn là lỗi, không tự biến thành no_tex. Chỉ giữ .tex/.bib;
không convert Word, .bbl hay parsing bibliography ở M1. Các archive chứa
member nguy hiểm, tên trùng, link hoặc vượt giới hạn vẫn bị từ chối theo đặc tả.


## S2 throughput investigation and update

S2 429 fallback backoff previously doubled across papers without a ceiling:
60, 120, 240, 480, 960, 1920, 3840, 7680 seconds. This can make a long
session mostly wait, even though each page has only three attempts. The new
`network.s2_max_backoff_seconds` defaults to 300 and bounds only the computed
fallback; server Retry-After and already persisted cooldown deadlines remain
respected. Updating code does not erase an existing long cooldown.

S2 now paces request starts (1.1 seconds with key by default), so response
latency does not get an additional full gap appended. Drive result publication
(copy/checksum/readback) runs in joined worker threads, allowing the other
service and RAM sampler to run while a large source is published. Cancellation
waits for publication before releasing the dataset lock. Reference disk accounting
only scans the references result, rather than rescanning the paper's TeX tree.
Request attempts are still durably checkpointed before network I/O.

After stopping the previous crawler, pull the update and restart Python before
importing it. Keep the existing persistent root, range, journal and services.json.
Resume skips terminal jobs; explicitly retry failed S2 jobs when ready:

```bash
PYTHONPATH=src python -m crawler.cli diagnose-references
PYTHONPATH=src python -m crawler.cli retry-failed --stages s2
PYTHONPATH=src python -m crawler.cli resume --stages s2
```

In Colab, after loading config, diagnostics can be called directly:

```python
from crawler.diagnostics import diagnose_references
print(diagnose_references(config))
```

Diagnostics read existing event logs and report HTTP counts (especially 429),
request time, wait time and remaining persisted cooldown. New logs also record
completed version snapshots and the actual number of reference entries. A
references succeeded count in status means versions with a complete snapshot,
not the number of referenced publications. These counters must not be confused.
No local dataset/run logs were available during this investigation, so the
specific cause of an existing Colab session's slowdown requires its diagnostics.
This patch has no live Colab throughput benchmark.


Reference-page recovery and S2 dispatch pacing are implemented in
`src/crawler/reference_worker.py` and `src/crawler/scheduler.py`.
Details of the reference-page recovery and S2 dispatch-pacing update:
[change report](docs/reference-resume-and-s2-pacing.md).

## Milestone 2 · Standardization

Phần B nằm trong `src/standardization`. Dùng Python 3.11 trở lên và cài
`src/requirements.txt`. Chạy bộ test B từ thư mục gốc bằng lệnh sau.

```bash
python -m pytest tests/test_b[123]_*.py tests/test_b_publication.py
```

Trên Windows, truyền danh sách file B trực tiếp để pytest không thu thập
test crawler M1 dùng `fcntl`.

```powershell
$bTests = @(Get-ChildItem tests -File | Where-Object {$_.Name -match '^test_b([123]_|_publication\.py$)'} | ForEach-Object {$_.FullName})
python -m pytest @bTests
```

C3 có thể gọi `standardize_publication` sau A1/A2/A3 để chuẩn hóa cây, đọc
bibliography theo version, hợp nhất reference và remap citation trước C2.
Xem [API và quy tắc tích hợp](docs/b-local-workflow-api.md).

## Milestone 3 · Quy trình nộp dataset theo thành viên

Quy trình chính thức là **handoff E1 → train/evaluate chung → package nhóm
trung gian → tách theo thành viên → tạo card cá nhân → upload**.

`matching.upload_hf stage` mặc định chỉ xuất sáu bảng và package manifest;
không yêu cầu `CARD_BODY`, không tạo README và không cho upload package trung
gian. `extract-member` lọc theo tập publication trong snapshot `papers` đã
pin, tự tạo README với thành viên, số publication, min/max ID và số dòng thực
tế của sáu bảng, rồi mới chốt checksum. Metrics trong card được ghi rõ là của
nhóm. Không cần train lại chỉ vì cập nhật cách đóng gói hoặc tạo card.

Chỉ khi muốn công bố dataset chung mới truyền `stage --card <README.md>`.
Các package nhóm cũ có README vẫn được hỗ trợ khi tách thành viên.

Notebook Colab: [M3 release pipeline](notebooks/m3_pipeline_colab.ipynb).
Hướng dẫn CLI và các kiểm tra SHA256: [M3 E3](docs/matching-e3.md).
Notebook gọi source từ commit của repo đã lưu cho run, không upload đè
`upload_hf.py` trong Colab. Source mới phải được commit/push trước khi các máy
khác hoặc Colab có thể tải nó từ GitHub.

## Milestone 3 · E2 Feature Engineering & LightGBM Matching

Code nằm ở `src/matching/features.py` và `src/matching/model.py`. Cài đặt lại
dependency trước khi chạy vì E2 bổ sung `pandas`, `scikit-learn`, `rapidfuzz`,
`lightgbm` và `matplotlib`.

```bash
python -m pip install -r src/requirements.txt
PYTHONPATH=src python -m matching.model \
  --dev \
  --bibtex runtime/parsed/bibtex.parquet \
  --references runtime/exports/EXPORT_ID/references.parquet \
  --elements runtime/parsed/elements.parquet \
  --groundtruth runtime/matching/groundtruth.parquet \
  --splits runtime/matching/e1_handoff/publication_split.parquet \
  --output-dir runtime/matching
```

`--references` nhận đường dẫn file hoặc thư mục. Khi nhận thư mục, script chọn
snapshot hợp lệ mới nhất. Khi chạy bản bàn giao, dùng đường dẫn tệp của bộ dữ
liệu chung. `--splits` đối chiếu file phân tập E1 với partition trong ground truth
trước khi huấn luyện.

Ground truth từ E1 có bốn cột `arxiv_id`, `citation_key`,
`groundtruth_arxiv_id`, `partition`. Nhãn của một cặp là 1 khi
`ref_arxiv_id == groundtruth_arxiv_id`, ngược lại là 0; entry có groundtruth
null là all-negative. Chỉ các cặp thuộc publication có `partition == 'train'`
mới được dùng để huấn luyện. Mô hình là `LGBMClassifier` với
`n_estimators=150`, `max_depth=5`, `learning_rate=0.05`, `random_state=42`.
Suy luận chạy trên mọi cặp của toàn bộ publication trong train/valid/test, sau
đó xếp hạng theo xác suất và lấy Top 5 cho mỗi `citation_key`.

Sáu feature của mỗi cặp `(bibtex_entry, reference)`:

| Feature | Ý tưởng |
| --- | --- |
| `feat_title_token_sort` | `rapidfuzz.fuzz.token_sort_ratio` của hai tiêu đề chia 100; chịu khác thứ tự từ. |
| `feat_title_char_tfidf` | Cosine TF-IDF char n-gram 3–5. Vocabulary và IDF được fit từ tiêu đề của publication train rồi áp dụng cho cả ba tập. |
| `feat_author_jaccard` | Jaccard trên tập họ tác giả; `Family, Given` lấy `Family`, `Given Family` lấy token cuối. |
| `feat_year_diff` | `|year_bib - year_ref|`, thiếu một bên thì 5.0; thời gian xuất bản là tín hiệu mạnh. |
| `feat_doi_match` | 1.0 khi cả hai DOI tồn tại và bằng nhau sau `lower()/strip()`, ngược lại 0.0. |
| `feat_hierarchy_cite` | 1.0 khi `citation_key` xuất hiện trong element `sentence` của cùng publication; tận dụng cây M2. |

`references.parquet` chuẩn M1 không có cột DOI; script tự nhận `ref_doi`/`doi`
hoặc `external_ids.DOI` nếu có, còn thiếu thì feature DOI bằng 0.0. Năm của
reference lấy từ `ref_year`, `year` hoặc bốn chữ số đầu của
`ref_submission_date`.

Outputs trong `--output-dir`:

- `predictions_raw.parquet`: đúng 9 cột theo đề bài (`arxiv_id`, `partition`,
  `citation_key`, `groundtruth_arxiv_id`, `cand_1`…`cand_5`); candidate thiếu
  để `None`.
- `candidate_scores.parquet`: mọi cặp kèm sáu feature và xác suất, phục vụ
  phân tích/poster.
- `lgbm_model.txt`: checkpoint LightGBM.
- `feature_importances.csv` và `feature_importances.png` (khi có matplotlib):
  bảng/biểu đồ split và gain importance.

Chạy test offline của E2:

```bash
python -m pytest -q tests/test_matching_features.py tests/test_matching_model.py
```

## Milestone 3 · E1 Ground Truth & Heuristic Matcher

Bản bàn giao E1 dùng corpus 20.000 publication của 4 thành viên. Có 400 nhãn
manual trên 20 publication và 595.650 nhãn heuristic trên 9.175 publication
khác nhau, tổng cộng 596.050 dòng. Quyết định, tên reviewer và thời gian của
nhãn manual gốc được giữ nguyên. Nhóm áp dụng quota cho 4 thành viên:

| Tập | Publication manual | Publication auto | Entry |
| --- | ---: | ---: | ---: |
| train | 12 | 9.167 | 595.494 |
| valid | 4 | 4 | 280 |
| test | 4 | 4 | 276 |

Chia theo publication bằng seed 42; một publication chỉ thuộc một tập.
[Đề M3, Data Modeling](https://hcmus-cs-ta.github.io/lab-book/intro-ds/statement/matching/)
ghi rõ số publication valid/test tính theo từng thành viên. Nhóm 4 người dùng
4 manual + 4 auto cho mỗi tập; Hiếu đã xác nhận TA chấp nhận phương án này.
Giữ nguyên release, không đổi partition hay huấn luyện lại chỉ vì review đọc
thiếu đoạn quy định per-member.

### File bàn giao

Dữ liệu thực **không nằm trong repository source**. Cây sau là thư mục local
sau khi tải/mount release. Locator được track tại
`config/matching-e1-release.json`, pin ZIP và manifest bằng SHA256. Release
`e1-d7bb40a` giữ nguyên 42 file đã bàn giao, gồm nhãn, plans, split và evidence.
ZIP đã được upload lên [Drive nhóm](https://drive.google.com/file/d/1mJhvG6HmVOAyIU4VwNEIzhGCeThbN5lL/view)
và tải lại qua HTTPS không dùng phiên đăng nhập để kiểm SHA256.
Locator chứa link tải cố định và trạng thái `published_sha256_verified`.
Đã chạy `fetch-handoff` và strict deep verification bằng đúng source commit
`19404c8ba8c00d3fa84cce514c71fdd8e1d30051` với ba bảng thật đã pin:
`corpus_validation=passed`, 596.050 entry (400 manual + 595.650 auto), đủ
5 evidence được giữ. Split không đổi: train 595.494, valid 280, test 276;
seed 42. Đây là kiểm tra release E1, chưa phải benchmark E2/E3 hoặc QC thủ công.
Không force-add Parquet, nhãn, archives hay reports vào Git.

```text
runtime/matching/
├── groundtruth.parquet
└── e1_handoff/
    ├── publication_split.parquet
    ├── label_audit.parquet
    ├── validation_report.json
    ├── manual_migration_receipts.json
    ├── manifest.json
    ├── _SUCCESS
    ├── manual/                  # 4 file nhãn Parquet gốc
    ├── plans/                   # 4 kế hoạch JSON tương ứng
    ├── provenance/              # Corpus/freeze/run manifests, ledger và input SHA256
    ├── evidence/                # Bằng chứng giữ nhãn gốc và xác nhận có phạm vi
    └── reports/                 # Log, breakdown, benchmark giới hạn và mẫu QC
```

`groundtruth.parquet` có đúng bốn cột `arxiv_id`, `citation_key`,
`groundtruth_arxiv_id`, `partition`. Target null biểu diễn không có match
trong tập reference ứng viên của publication. `label_audit.parquet` lưu nguồn
nhãn và reviewer; source path trong audit là dấu vết lần chạy gốc, không phải
đường dẫn cấu hình bắt buộc của máy nhận. Manifest lưu checksum để kiểm tra
khi bàn giao. Các bảng M1/M2 đầy đủ lấy từ [Drive dữ liệu nhóm](https://drive.google.com/drive/folders/1n-LCjKMnr0616VMHGKhaLy9IW2yHFqOB),
không được sao chép vào Git. Groundtruth là artifact nội bộ hỗ trợ E1/E2/E3,
không phải bảng thứ bảy trong dataset HF chính thức gồm sáu bảng.

Toàn bộ `runtime/` bị bỏ qua bởi `.gitignore`. Dữ liệu từng xuất hiện trong
lịch sử PR; việc bỏ tracking chỉ làm sạch tree hiện tại, không xóa lịch sử.
Không tự force push hoặc rewrite history; nhóm/TA chốt cách merge/lịch sử PR.

### Cài đặt và kiểm tra

Từ thư mục gốc repo:

```bash
python -m pip install -r notebooks/requirements-labeling.txt
PYTHONPATH=src python -m matching.groundtruth fetch-handoff --locator config/matching-e1-release.json --archive /path/to/handoff.zip --out runtime/matching
PYTHONPATH=src python -m matching.groundtruth verify-handoff --verify runtime/matching
python -m pytest -q tests/test_matching_*.py
```

PowerShell đặt biến môi trường bằng `$env:PYTHONPATH = 'src'`, rồi chạy
`python -m matching.groundtruth verify-handoff --verify runtime/matching`. Lệnh kiểm tra checksum,
schema, số dòng, enum, kế hoạch gốc, quota từng reviewer và toàn nhóm, seed,
nguồn gốc từng publication, audit và bằng chứng giữ nhãn manual.
Mặc định là `--mode strict`; `--mode integrity` chỉ kiểm tính nguyên vẹn và
nhất quán nội bộ, không được dùng để tuyên bố đã nghiệm thu quota E1.
E2 dùng trực tiếp `runtime/matching/groundtruth.parquet` như
lệnh `matching.model` ở phần trên; vẫn cần cung cấp các bảng M1/M2 tương ứng.

`fetch-handoff` chỉ ghi vào thư mục mới, kiểm ZIP SHA256, đường dẫn an toàn,
manifest SHA256 và strict handoff trước khi công bố thư mục đích. Với URL
release HTTPS đã được nhóm duyệt, dùng `--url` thay cho `--archive`. Checksum
là kiểm tra nội dung đã pin, không phải chữ ký xác thực chống sửa có chủ ý.
CI chạy tests synthetic trên Windows/Linux và job real-release tải ZIP từ
locator để kiểm handoff. Workflow dispatch có thể cung cấp `release_url` thay
thế nhưng SHA256 vẫn phải khớp. Job này không phải deep verification của
corpus M1/M2 chưa tải; lệnh deep bên dưới cần đủ ba bảng đã pin.
Hướng dẫn tích hợp E3 nằm trong `docs/matching-e3.md`.
Để tải trực tiếp release đã công bố, bỏ `--archive /path/to/handoff.zip`;
lệnh dùng `download_url` đã pin trong locator.

Kiểm tra sâu trên corpus thực đã pin bằng checksum:

```bash
PYTHONPATH=src python -m matching.groundtruth verify-handoff --verify runtime/matching --mode strict --bibtex /release/m2/bibtex.parquet --references /release/m1/references.parquet --papers /release/m1/papers.parquet
```

Ba đường dẫn `/release/...` là ví dụ, thay bằng bảng hợp nhất đã chọn; không
trỏ vào thư mục có nhiều snapshot rồi tự lấy bản mới nhất. Khi không truyền
corpus, verifier ghi rõ `corpus_validation: not_requested`. Khi có đủ ba bảng,
verifier đối chiếu SHA256, logical fingerprint, mọi key với BibTeX, target
với references cùng publication và toàn bộ keys của các bài auto.

`provenance/source_inputs.json` cung cấp Drive file ID và SHA256 của đầu vào
từng thành viên để tải/kiểm tra lại; `manifest.json` pin checksum các bảng hợp
nhất. Các locator có checksum giúp phát hiện thay đổi nội dung, không khẳng
định thư mục Drive là kho bất biến. Ledger ghi cả bài chọn và bài loại.
Source matcher gốc được lưu dạng `.py.txt` để đối chiếu checksum của lần auto,
không phải module chạy mới.

`evidence/acceptance.json` ghi người xác nhận Hiếu, chỉ thị đã nhận, số lượng
và đúng các key được giữ. Giữ nguyên reviewer/thời gian gán nhãn gốc của Kiên.
Source từng version, checksum, raw bibitem và vị trí ký tự được bàn giao để
kiểm tra độc lập. Lệnh xuất nhóm yêu cầu `--acceptance /path/to/acceptance.json`;
riêng cờ `--accept-retained-no-match` không thay thế bản xác nhận có phạm vi.
`recovery_review.json` giữ bản ghi phục hồi trước xác nhận; quyết định chấp
nhận cuối cùng nằm trong `acceptance.json`, không suy ra từ cờ pending lịch sử.

Các fingerprint dùng chung quy tắc canonical: sắp xếp key, bỏ reference thiếu
ID, gộp duplicate giống hệt và từ chối duplicate mâu thuẫn. Encoding SHA256 của
input đã canonical giữ nguyên, nên fingerprint corpus đã bàn giao không đổi.

### Báo cáo chất lượng và tích hợp E2/E3

`reports/label_breakdown.json` ghi matched/no-match, positive rate và denominator
theo manual/auto và train/valid/test. `reports/auto_qc_sample.parquet` chọn
120 entry có seed để người gán nhãn kiểm tra: 20 matched và 20 no-match mỗi tập.
Mẫu hiện chờ người kiểm tra, không phải 120 nhãn đã được xác nhận.

Trên corpus đã chốt, E2 tạo 15.033.827 candidate pairs cho các publication
được chọn, trong đó 14.959.848 pairs thuộc entry train đã gán nhãn. Đây là số
đếm thực, không phải số entry nhân một số ứng viên giả định. Báo cáo benchmark
giới hạn trong `reports/` không thay thế việc chạy toàn bộ E2/E3 trên máy đích.
E1 không thay đổi code E2 hay cắt bớt nhãn để giảm RAM.

`provenance/integration_contract.json` ghi đường dẫn split đúng, schema chín
cột predictions và yêu cầu pin cả năm bảng nguồn. Tại thời điểm bàn giao E1,
elements và hierarchy còn chờ hợp nhất. Lần chạy E3 đã kiểm tra cả năm bảng
theo checksum trong `config/matching-e3-corpus.json`. Với E3, báo MRR@5 tổng hợp theo đề và thêm manual-only/auto-only,
kèm denominator; không đổi schema predictions hoặc xem entry chưa gán là
no-match. Nhãn auto là silver nên chỉ số trên auto không thay cho đánh giá
độ đúng theo người gán nhãn.

### Tạo candidate pool và gán nhãn

`src/matching/candidate_pool.py` đọc BibTeX M2 và references M1, tạo toàn bộ
cặp m × n trong từng publication. Entry không có ứng viên vẫn được giữ.

Mở `notebooks/labeling_tool.ipynb`, chạy Cell 1 chuẩn bị công cụ, Cell 2 mở
biểu mẫu, Cell 3 thao tác gán nhãn và Cell 4 kết thúc/bàn giao. Các path dữ
liệu để trống cho người dùng tự điền. Nhãn được lưu ngay sau khi chọn;
tiếp tục nhãn cũ phải dùng cùng kế hoạch và snapshot. Notebook Colab mặc định
lấy source nhánh `feat/m3-labelling-heuristics` của PR #58, tạo checkout riêng
theo ref, in commit thực tế và kiểm tra API `AnnotationNotebook` trước khi báo
sẵn sàng. Không pull vào thư mục `arxiv_m3_e1` cũ. Checkout đã bị sửa hoặc sai
receipt sẽ bị chặn, không tự reset. Local dùng source trong repo hiện tại.
Sau khi merge, bản phát hành notebook có thể đổi ref mặc định sang main/tag;
người triển khai cũng có thể đặt biến môi trường `ARXIV_E1_REF` trước Cell 1.

CLI auto cho dữ liệu riêng, không cần thêm cell auto vào notebook manual:

```bash
PYTHONPATH=src python -m matching.auto_matcher --bibtex /path/to/bibtex.parquet --references /path/to/references.parquet --out runtime/auto_new --batch-publications 100 --workers 4
```

Thêm `--resume` với nguyên input, policy và cấu hình để tiếp tục các lô đã
hoàn thành. `auto_matcher.py` chứa cả quy tắc matching và điều phối lô.
Input phải được giữ bất biến trong toàn bộ phiên chạy. Writer giữ khóa
`<output>.writer.lock` từ trước khi đọc cấu hình tới lúc công bố `_SUCCESS`;
tiến trình thứ hai bị chặn. Thư mục tạm có mã session riêng và không xóa dữ
liệu tạm của phiên khác. Run schema 3 copy input sang `_inputs/` riêng, kiểm
SHA256 copy và đặt read-only; snapshot không được overwrite. Worker chỉ đọc
snapshot và băm chính buffer truyền vào Parquet reader. Receipt batch ràng
buộc với hash config gồm input, policy, implementation và batch selection.
`implementation_checksums` pin `auto_matcher.py`, `candidate_pool.py` và source
package standardization dùng cho DOI/helpers. Worker, resume và freeze đều
đối chiếu code; sửa riêng dependency cũng chặn reuse batch cũ. Bản freeze lưu
nguyên source đã pin để kiểm tra sau này.
Như vậy worker không thể đọc B từ đường dẫn nguồn rồi ghi nhãn dưới hash A,
kể cả source bị đổi A → B → A trong phiên. Trước `_SUCCESS`, writer kiểm lại
cả source và snapshot. Nếu phát hiện drift, ghi `invalidated.json` trước khi
nhả khóa; run đó không được resume dù source đã phục hồi. Giữ batch/log để
điều tra và dùng output mới, không tự xóa batch lỗi. Run schema 1/2 không tự
migrate sang schema 3. Verifier có nhánh đọc archive legacy, báo phạm vi
`legacy_matcher_only`; không viết lại receipt cũ để giả định dependency đã pin.
Nếu tiến trình bị kill để lại khóa, không xóa khóa khi còn parent/worker đang
chạy. Công cụ cố ý không tự thu hồi khóa stale. Người vận hành phải dừng/xác
minh toàn bộ parent và worker trên máy được ghi trong khóa, giữ bản sao khóa
và log sự cố, rồi mới dời khóa sang tên lưu trữ để resume. Khi không xác minh
được máy cũ, dùng output mới; không cưỡng ép ghi chung output.

Cả writer một lượt và writer theo lô đều xuất checksum cho ba file
`auto_labels.parquet`, `pair_evidence.parquet`, `review_queue.parquet`.
Ground truth và công cụ review kiểm tra receipt trước khi đọc nhãn. Run cũ
không có checksum bị từ chối: chạy lại từ input đã pin vào thư mục mới để tạo
receipt mới; không có cờ bỏ qua kiểm tra hoặc tự băm rồi coi dữ liệu cũ là đã
được xác minh.

`matching.group_tools freeze --verify <freeze>` yêu cầu checksum của toàn bộ
file trong thư mục đóng băng, gồm nhãn auto, pair evidence, review queue,
danh sách chọn bài, đầu vào và receipts nguồn. Verifier kiểm tiếp receipt
auto/corpus bên trong và đối chiếu fingerprint của chúng. Thư mục freeze là
bất biến; lưu log kiểm tra và ghi chú ở ngoài thư mục đó.
DOI hợp lệ trùng nhau cho match. Nếu thiếu DOI, matcher
so tiêu đề bằng SequenceMatcher trên token đã chuẩn hóa/sắp xếp, ngưỡng
0,85 và có ít nhất một họ tác giả trùng. Nhiều ứng viên đạt hoặc bằng chứng
DOI mâu thuẫn đủ mạnh được giữ để review. Đây là policy
`doi_or_title_surname_v2`, không phải phép tính RapidFuzz token-sort của E2.

### Kiểm tra nguồn nhóm và evidence holds

`matching.group_tools inputs` đối chiếu checksum của M1/M2 và fingerprint
danh sách publication. Hai exporter hiện tại cùng dùng SHA256 của JSON danh
sách ID đã sắp xếp (`sorted_publication_ids_json_v1`); fingerprint này chỉ
chứng minh phạm vi publication, không chứng minh bytes source hay policy
parser giống nhau. Nếu manifest M2 có `input_fingerprints` từng publication,
chúng phải khớp checkpoint. Các bản có contract fingerprint khác không được
so trực tiếp như cùng một phép băm.

Thiếu manifest M2 hoặc fingerprint không thể đối chiếu sẽ chặn merge mặc định.
Ngoại lệ phải có `compatibility_acceptance` trong source JSON, gồm
`confirmed_by`, `recorded_at`, `reason`, `limitations` đúng các hạn chế được
báo và `input_checksums` đúng SHA256 của `M1/manifest.json`,
`M2/checkpoint.json`, `M2/bibtex.parquet`, thêm `M2/manifest.json` nếu có.
Báo cáo vẫn ghi `source_assurance: reduced`; ngoại lệ không biến thành nguồn
đã được chứng minh coherent. Cần pin cùng manifest M2 khi bàn giao elements
và hierarchy cho E2/E3.

`matching.groundtruth group --freeze <freeze> --out <new-output>` không cần
file evidence nếu `manual_evidence_checks.json` rỗng. Khi có holds, dùng
`--evidence-cases <cases.json>`: danh sách mỗi case chứa `source_member`,
`publication`, `evidence_review`, `exact_recovery`, `evidence_source_root`,
`acceptance`. Mỗi case có bản xác nhận riêng ràng buộc đúng file manual gốc,
fingerprint và các entry; tất cả holds phải được phủ đúng một lần theo
`(source_member, arxiv_id, citation_key)`. Không tự tạo xác nhận cho người dùng.
Ba đường dẫn evidence cũ và `--acceptance` vẫn dùng được cho một case.

Group export schema 2 ghi inventory `verification/cases.json` phiên bản 1,
ràng buộc từng case với member, publication, manual gốc và acceptance. Để lắp
portable handoff mới có thể tái lập, chạy:

```bash
PYTHONPATH=src python -m matching.groundtruth assemble-handoff --export /path/to/group-export --freeze /path/to/freeze --out /path/to/new-portable-release
```

Lệnh kiểm receipt, giữ byte nhãn/manual/plans, copy các case và source archives
với checksum rồi chạy strict/deep verification trên corpus đã pin. Portable
manifest schema 3 dùng inventory cho nhiều case; verifier yêu cầu phủ đúng mọi
hold và đối chiếu từng bộ candidates với references thật khi chạy deep.
Archive single-case cũ tiếp tục được đọc, không đổi nhãn hay bytes.

E3 đối chiếu predictions với ground truth theo
`(arxiv_id, citation_key, partition)`. Metric `mrr-at-5-all-labelled-v1` lấy
trung bình reciprocal rank trên tất cả entry đã gán nhãn. Nhãn no-match và
target nằm ngoài top 5 đóng góp 0. Entry chưa gán nhãn nằm ngoài mẫu số.

| Split | Đã gán nhãn | Có match | No-match | MRR@5 | Manual (số nhãn) | Auto (số nhãn) |
|---|---:|---:|---:|---:|---:|---:|
| Valid | 280 | 116 | 164 | 0,414286 | 0,4125 (80) | 0,415 (200) |
| Test | 276 | 82 | 194 | 0,297101 | 0,475 (80) | 0,224490 (196) |

Điểm phụ `mrr_at_5_matching_only` bằng 1,0 trên cả hai split. Mô hình ở
`0f754de` tạo 597.381 predictions. Sau khi sửa mẫu số ở `c6d5607`, nhóm dùng
lại predictions có receipt để tính điểm, đối chiếu kết quả từ shards và
kiểm tra gói group cùng bốn gói thành viên. Bốn tập publication rời nhau,
mỗi tập có 5.000 bài; hợp của chúng phủ đủ 20.000 bài và tổng số dòng khớp
gói group ở cả sáu bảng. Đây là kết quả kiểm tra local trước khi publish.
Xem [quy trình E3](docs/matching-e3.md#run-e2-and-package-the-predictions) và
[Dataset Card](docs/huggingface/README.md) cho sáu bảng Hugging Face.
QC thủ công 120 trường hợp là hạng mục nghiệm thu riêng.

E1 được tổ chức thành năm module, bên cạnh hai module E2 có sẵn:

| Module E1 | Chức năng |
| --- | --- |
| `candidate_pool.py` | Tạo ứng viên, kiểm tra định danh và fingerprint snapshot. |
| `labeling.py` | Kế hoạch lấy mẫu, lưu nhãn, CLI, bảng gán nhãn và biểu mẫu notebook. |
| `auto_matcher.py` | Heuristic matcher, xử lý theo lô và resume. |
| `groundtruth.py` | Hợp nhất nhãn, chuyển đổi corpus nhóm, chia tập và kiểm tra bàn giao. |
| `group_tools.py` | Ghép đầu vào nhiều thành viên và đóng băng tập auto. |

Các lệnh phụ dùng cùng năm module này:

```bash
PYTHONPATH=src python -m matching.labeling plan --help
PYTHONPATH=src python -m matching.group_tools inputs --help
PYTHONPATH=src python -m matching.group_tools freeze --help
PYTHONPATH=src python -m matching.groundtruth group --help
```

Không cần các module trung gian riêng cho notebook, bảng, batch hay handoff.
Các công cụ xử lý nhóm yêu cầu đầu
vào và bằng chứng của lần chạy gốc; bộ bàn giao không kèm toàn bộ runtime.
Không bỏ kiểm tra fingerprint hoặc tự đổi entry thiếu dữ liệu thành no-match.

Auto là nhãn heuristic (silver), không phải xác nhận thủ công toàn corpus.
Tập 9.175 bài được lọc theo chất lượng và kết quả matcher, nên không dùng
tỉ lệ đúng trên tập đó làm ước lượng không thiên lệch cho toàn bộ 20.000 bài.
