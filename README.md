# dao-tai-lieu-2598

Bot đào tài liệu dinh dưỡng công khai (văn bản pháp luật, hướng dẫn của cơ quan y tế, hội chuyên môn) và OCR tiếng Việt + Anh, chạy mỗi đêm trên GitHub Actions.

- `dao_tai_lieu.py`: đi một vòng các nguồn trong `so_nguon.json` (chỉ nguồn mở, không chặn bot); tôn trọng `robots.txt`, 5 giây/tên miền, gặp 429/403/503 thì ngưng tên miền đó; 50 MB/tệp, 500 MB/ngày; không tải trùng (URL và SHA-256).
- `ocr_tai_lieu.py`: PDF scan → Tesseract (`tessdata_best` vie+eng) → PDF có chữ + `.txt`; PDF có sẵn chữ thì chỉ trích `.txt`.
- `chay_dem.sh`: kéo trạng thái từ Drive → đào → OCR → đẩy Drive.
- `.github/workflows/dao-dem.yml`: lịch 00:15 giờ Việt Nam và nút chạy tay.

Không lưu tài liệu trong repo. Tài liệu và mục lục chống trùng nằm trên Drive riêng (Secret `RCLONE_CONF`, quyền `drive.file`).

Thử ở máy (thay Drive bằng thư mục thường):

```sh
REMOTE=/tmp/drive_gia SO_NGUON_TOI_DA=5 bash chay_dem.sh
```
