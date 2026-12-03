# M3 đúng source code và SHA256: hướng dẫn release

Notebook chính: [m3_pipeline_colab.ipynb](../notebooks/m3_pipeline_colab.ipynb).

## Phạm vi

Nhóm đã hoàn tất E1. Bắt đầu lại quy trình bằng việc nhập và strict/deep verify handoff E1 gốc, không làm lại manual labeling, không thay nhãn hoặc chia tập. Từ đó chạy E2/E3 mới ở release mode theo CLI hiện có. Không dùng cell kiểm tương đương nội dung để thay kiểm SHA256 và không upload ngoài CLI.

Các kết quả development cũ được giữ để đối chiếu, không được đổi mode hoặc sửa receipt thành release. Chọn RUN_ID mới. Việc chạy lại E2 tạo training_manifest và chuỗi provenance đúng source code.

## Input đã kiểm chứng

Gói `runtime/matching/m3-release-inputs.zip` chứa:

```text
groundtruth.parquet
e1_handoff/              # Nguyên handoff và evidence
corpus/m1/              # papers, references
corpus/m2/              # bibtex, elements, hierarchy
member_papers/          # papers của Hieu, Tan, kien, theanh
```

Gói này được tạo từ artifact đã tồn tại trong workspace local, không tải trực tiếp từ Drive của người dùng. Năm bảng đã được đối chiếu với config release. ZIP vận chuyển này mới tạo, không phải `handoff.zip` lịch sử; hash ZIP riêng không cần và không được ghi đè archive_sha256 của locator E1. Handoff bên trong giữ nguyên bytes.

SHA256 gói ZIP:

```text
987be64a2cc6ad187b05a57df37cdd8f9cb12581a28868d3a62aba151dfdf2d1
```

Kích thước 1.355.065.166 bytes, khoảng 1,36 GB. Upload nguyên ZIP lên Drive. Không cần giải nén rồi ghi lại Parquet.

## Cách chạy

1. Upload notebook mới lên Colab, không dùng notebook cũ đã thay cell 6.
2. Upload ZIP input lên Drive, ví dụ `MyDrive/arxiv/m3-release-inputs.zip`.
3. Sửa HANDOFF_SOURCE đúng đường dẫn bằng Copy path trong bảng Files. BACKUP_ROOT phải là thư mục có quyền ghi.
4. Giữ MODE='release', đặt RUN_ID mới như `m3-strict-release-001`.
5. Chạy bước 1–6. Chỉ tiếp tục khi tất cả pins/SHA256 đạt, corpus_validation='passed' và quan hệ bảng hợp lệ.
6. Xem RAM/disk ở bước 7. Đặt RUN_TRAINING=True ở bước 8 để train mới. Đợi backup model-run thành công.
7. Chạy bước 9: validate predictions và metrics. Không sửa công thức đánh giá trong source; báo cáo giữ cả MRR chính và matching-only.
8. Bước 10 chạy stage mặc định: tạo package nhóm không có README, không cần CARD_BODY/CARD_READY. Source upload_hf.py phải có thay đổi này trong commit đã checkout; notebook kiểm khả năng trước khi chạy. Không upload đè module Python trong Colab.
9. Bước 11 chọn MEMBER_TO_EXPORT rồi tách dataset theo pins từng người. Lặp bước này cho người khác với output riêng.
10. Ghi nhận SHA256 package manifest. Bước 12 điền HF_REPO_ID, APPROVED_MANIFEST_SHA256, đặt PUBLISH=True rồi đăng nhập qua prompt kín. CLI kiểm package trước khi tạo/cập nhật dataset public.

Gói input ban đầu được đối chiếu với pins ở commit `c1a6ca04b51e5e40eb74d9e9437dbc300a1e6540`. Quy trình card cá nhân mới yêu cầu commit chứa cập nhật stage/extract-member và giữ các pins tương ứng; không checkout commit cũ đó để dùng tính năng đóng gói mới. Mặc định notebook lấy main mới nhất rồi pin SHA cho run. Nếu main đã đổi config/contract, notebook sẽ dừng. Không sửa hash để ép dữ liệu khớp main mới.

## Các lệnh source thực sự được gọi

- E1: `verify_handoff(..., mode='strict', bibtex=..., references=..., papers=...)`.
- Pins: `matching.release.verify_release` và `package_release_pins`.
- E2: `python -m matching.model --release-root ...`.
- E3: `matching.validate_predictions`, `matching.metrics`, `matching.upload_hf stage`, đều với `--release-root`. Stage mặc định là package trung gian không upload được; extract-member tạo Dataset Card cá nhân trước khi tính checksum.
- Bàn giao: `matching.upload_hf extract-member` và `matching.upload_hf upload`.

Không dùng `--dev`. Không sửa manifest, receipt, nhãn hoặc split.

## Mất phiên Colab

Chạy lại bước 1–3 với cùng RUN_ID/mode/commit rồi restore release-inputs vào WORK/'handoff'. Bỏ qua bước 4; chạy 5–6 để đặt biến và xác minh lại. Nếu train đã xong, restore model-run vào WORK/'model-run', bỏ qua cell train. Nếu đánh giá xong, restore evaluated-run thay model-run. Không restore cả hai lên cùng thư mục.

Backup chỉ có giá trị khi COMPLETE và checksum hợp lệ. E2 không hỗ trợ resume giữa train; dừng giữa chừng trước backup thì train lại. Không chạy hai notebook cùng RUN_ID.

## Giới hạn xác minh

Input local được kiểm với pins và deep E1 trước khi bàn giao. Notebook được kiểm cú pháp và cách truyền tham số, không phải tuyên bố rằng lần train/upload Colab mới đã thực hiện. Các kết quả cũ không tự trở thành kết quả của run mới.
