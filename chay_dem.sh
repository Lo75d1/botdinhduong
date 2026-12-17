#!/usr/bin/env bash
# Một lượt đêm: kéo trạng thái từ Drive -> đào -> OCR -> đẩy Drive -> đẩy trạng thái.
# Chạy trên GitHub Actions (xem .github/workflows/dao-dem.yml); thử ở máy thì đặt REMOTE là một thư mục thường.
#
# Biến môi trường:
#   REMOTE           nơi cất trên Drive (mặc định gdrive:2598-server-dao)
#   GOC              thư mục làm việc tạm (mặc định ./kho)
#   SO_NGUON_TOI_DA  0 = mọi nguồn đủ điều kiện; số > 0 để chạy thử ít nguồn
#   MAX_PHUT_DAO     trần thời gian đào (mặc định 60)
#   PY               lệnh python (mặc định python3)
set -euo pipefail

REMOTE=${REMOTE:-gdrive:2598-server-dao}
GOC=${GOC:-./kho}
SO_NGUON_TOI_DA=${SO_NGUON_TOI_DA:-0}
MAX_PHUT_DAO=${MAX_PHUT_DAO:-60}
PY=${PY:-python3}
DIR=$(cd "$(dirname "$0")" && pwd)

hom_nay=$(date +%F)
ngay_dir="$GOC/cho_day/$hom_nay"
mkdir -p "$GOC/bao_cao" "$GOC/cho_ocr"

echo "== 1. Kéo trạng thái từ Drive"
rclone copy "$REMOTE/_trang_thai" "$GOC" \
  --include "muc_luc_server.jsonl" --include "trang_thai_trang.json" --include "muc_luc.jsonl" || true
rclone copy "$REMOTE/_cho_ocr" "$GOC/cho_ocr" 2>/dev/null || true
echo "   tồn chờ OCR: $(find "$GOC/cho_ocr" -name '*.pdf' | wc -l) tệp"

echo "== 2. Đào"
thu_them=()
[ "$SO_NGUON_TOI_DA" -gt 0 ] && thu_them=(--so-nguon-toi-da "$SO_NGUON_TOI_DA")
rc=0
"$PY" "$DIR/dao_tai_lieu.py" --goc "$GOC" --so-nguon "$DIR/so_nguon.json" \
  --muc-luc-goc "$GOC/muc_luc.jsonl" --max-phut "$MAX_PHUT_DAO" "${thu_them[@]}" || rc=$?
if [ "$rc" -eq 2 ]; then
  echo "Thiếu sổ nguồn hoặc mục lục chống trùng -> dừng, không đẩy gì." >&2
  exit 2
fi
mkdir -p "$ngay_dir"

echo "== 3. OCR (tệp mới hôm nay + tồn)"
"$PY" "$DIR/ocr_tai_lieu.py" "$ngay_dir" "$GOC/cho_ocr" --ket-qua "$GOC/bao_cao/$hom_nay-ocr.json"

# Tồn đã OCR xong -> gộp vào gói hôm nay (thư mục _ton), nhớ để xóa khỏi _cho_ocr trên Drive
da_xong_ton=()
while IFS= read -r -d '' f; do
  txt="${f%.pdf}.txt"
  [ -f "$txt" ] || continue
  rel="${f#"$GOC/cho_ocr/"}"
  dich="$ngay_dir/_ton/$(dirname "$rel")"
  mkdir -p "$dich"
  mv "$f" "$txt" "$dich/"
  [ -f "${f%.pdf}_ocr.pdf" ] && mv "${f%.pdf}_ocr.pdf" "$dich/"
  da_xong_ton+=("$rel")
done < <(find "$GOC/cho_ocr" -name '*.pdf' ! -name '*_ocr.pdf' -print0)

# Tệp mới chưa kịp OCR (vượt trần) -> đưa vào _cho_ocr cho đêm sau
while IFS= read -r -d '' f; do
  [ -f "${f%.pdf}.txt" ] && continue
  case "$f" in "$ngay_dir/_ton/"*) continue ;; esac
  rel="${f#"$ngay_dir/"}"
  rclone copyto "$f" "$REMOTE/_cho_ocr/$hom_nay/$rel"
done < <(find "$ngay_dir" -name '*.pdf' ! -name '*_ocr.pdf' -print0)

# Ghi kết quả OCR vào bản tin ngày
"$PY" - "$GOC/bao_cao/$hom_nay.md" "$GOC/bao_cao/$hom_nay-ocr.json" <<'EOF'
import json, sys, pathlib
md, kj = pathlib.Path(sys.argv[1]), json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
dong = ["", "## OCR", f"- OCR: {len(kj['ocr'])} tệp, {kj['so_trang_ocr']} trang, {kj['giay']} giây",
        f"- Trích chữ sẵn có: {len(kj['trich_chu'])} tệp", f"- Để đêm sau: {len(kj['chua_ocr'])} tệp"]
dong += [f"- `{pathlib.Path(x['tep']).name}`: {x['trang']} trang" for x in kj["ocr"]]
dong += [f"- LỖI `{pathlib.Path(x['tep']).name}`: {x['loi']}" for x in kj["loi"]]
with md.open("a", encoding="utf-8") as f:
    f.write("\n".join(dong) + "\n")
EOF

echo "== 4. Đẩy Drive"
if [ -n "$(find "$ngay_dir" -type f | head -1)" ]; then
  goi="$GOC/$hom_nay-$(date +%H%M).tar.gz"
  tar -czf "$goi" -C "$ngay_dir" .
  rclone copy "$goi" "$REMOTE/$hom_nay/"
  rclone copy "$ngay_dir" "$REMOTE/van_ban/$hom_nay" --include "*.txt"   # chữ để Anti đọc thẳng, khỏi giải nén
  echo "   đã đẩy $(basename "$goi") ($(du -h "$goi" | cut -f1))"
else
  echo "   không có tệp mới"
fi

echo "== 5. Đẩy trạng thái"
# bản tin kèm giờ chạy: chạy tay nhiều lần trong ngày không ghi đè nhau
gio=$(date +%H%M)
mv "$GOC/bao_cao/$hom_nay.md" "$GOC/bao_cao/$hom_nay-$gio.md"
mv "$GOC/bao_cao/$hom_nay-ocr.json" "$GOC/bao_cao/$hom_nay-$gio-ocr.json"
for f in muc_luc_server.jsonl trang_thai_trang.json; do
  [ -f "$GOC/$f" ] && rclone copy "$GOC/$f" "$REMOTE/_trang_thai/"
done
rclone copy "$GOC/bao_cao" "$REMOTE/_trang_thai/bao_cao"
for rel in "${da_xong_ton[@]+"${da_xong_ton[@]}"}"; do
  rclone deletefile "$REMOTE/_cho_ocr/$rel" || true
done
echo "   xóa khỏi hàng chờ OCR: ${#da_xong_ton[@]} tệp"
echo "Xong. Bản tin: _trang_thai/bao_cao/$hom_nay-$gio.md"
