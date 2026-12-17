#!/usr/bin/env bash
# Một lượt đêm: kéo trạng thái từ Drive -> đào -> OCR -> đẩy Drive -> đẩy trạng thái.
# Chạy trên GitHub Actions (xem .github/workflows/dao-dem.yml); thử ở máy thì đặt REMOTE là một thư mục thường.
#
# Biến môi trường:
#   REMOTE           nơi cất trên Drive (mặc định gdrive:2598-server-dao)
#   GOC              thư mục làm việc tạm (mặc định ./kho)
#   SO_NGUON_TOI_DA  0 = mọi nguồn đủ điều kiện; số > 0 để chạy thử ít nguồn
#   MAX_PHUT_DAO     trần thời gian đào (mặc định 60)
#   NUOC             chỉ đào các nước này (vd: VN hoặc VN,INTL; trống = mọi nước)
#   BO_NUOC          bỏ qua các nước này (vd: VN; trống = không bỏ)
#   CHI_LIET_KE      1/true = chỉ chạy --kho in bảng nguồn ra log, bỏ qua OCR & đẩy Drive
#   NGHIEN_CUU       1/true = chạy kèm mô-đun nghiên cứu Europe PMC + OpenAlex + tạp chí VN (mặc định 1)
#   CHI_TAP_CHI_VN   1/true = chỉ chạy phần tạp chí VN OAI-PMH (--chi-tap-chi-vn)
#   PY               lệnh python (mặc định python3)
set -euo pipefail

REMOTE=${REMOTE:-gdrive:2598-server-dao}
GOC=${GOC:-./kho}
SO_NGUON_TOI_DA=${SO_NGUON_TOI_DA:-0}
MAX_PHUT_DAO=${MAX_PHUT_DAO:-60}
NUOC=${NUOC:-}
BO_NUOC=${BO_NUOC:-}
CHI_LIET_KE=${CHI_LIET_KE:-0}
NGHIEN_CUU=${NGHIEN_CUU:-1}
CHI_TAP_CHI_VN=${CHI_TAP_CHI_VN:-0}
PY=${PY:-python3}
DIR=$(cd "$(dirname "$0")" && pwd)

chi_liet_ke_flag=0
case "$CHI_LIET_KE" in
  1|true|TRUE|True|yes|YES) chi_liet_ke_flag=1 ;;
esac

nghien_cuu_flag=0
case "$NGHIEN_CUU" in
  1|true|TRUE|True|yes|YES) nghien_cuu_flag=1 ;;
esac

chi_tap_chi_vn_flag=0
case "$CHI_TAP_CHI_VN" in
  1|true|TRUE|True|yes|YES) chi_tap_chi_vn_flag=1 ;;
esac

hom_nay=$(date +%F)
ngay_dir="$GOC/cho_day/$hom_nay"
mkdir -p "$GOC/bao_cao" "$GOC/cho_ocr" "$GOC/nghien_cuu" "$GOC/nghien_cuu_vn"

echo "== 1. Kéo trạng thái từ Drive"
rclone copy "$REMOTE/_trang_thai" "$GOC" \
  --include "muc_luc_server.jsonl" --include "trang_thai_trang.json" \
  --include "muc_luc.jsonl" --include "nghien_cuu.jsonl" --include "trang_thai_nghien_cuu.json" || true
if [ "$chi_liet_ke_flag" -eq 0 ]; then
  rclone copy "$REMOTE/_cho_ocr" "$GOC/cho_ocr" 2>/dev/null || true
  echo "   tồn chờ OCR: $(find "$GOC/cho_ocr" -name '*.pdf' | wc -l) tệp"
fi

echo "== 2. Đào"
thu_them=()
[ "$SO_NGUON_TOI_DA" -gt 0 ] && thu_them+=(--so-nguon-toi-da "$SO_NGUON_TOI_DA")
[ -n "$NUOC" ] && thu_them+=(--nuoc "$NUOC")
[ -n "$BO_NUOC" ] && thu_them+=(--bo-nuoc "$BO_NUOC")
if [ "$chi_liet_ke_flag" -eq 1 ]; then
  thu_them+=(--kho)
  [ -f "$GOC/muc_luc.jsonl" ] && thu_them+=(--muc-luc-goc "$GOC/muc_luc.jsonl")
else
  thu_them+=(--muc-luc-goc "$GOC/muc_luc.jsonl")
  if [ "$chi_tap_chi_vn_flag" -eq 1 ]; then
    thu_them+=(--chi-tap-chi-vn --cau-hoi "$DIR/cau_hoi_nghien_cuu.json" --tap-chi-vn "$DIR/tap_chi_vn.json")
  elif [ "$nghien_cuu_flag" -eq 1 ]; then
    thu_them+=(--nghien-cuu --cau-hoi "$DIR/cau_hoi_nghien_cuu.json" --tap-chi-vn "$DIR/tap_chi_vn.json")
  fi
fi
rc=0
"$PY" "$DIR/dao_tai_lieu.py" --goc "$GOC" --so-nguon "$DIR/so_nguon.json" \
  --max-phut "$MAX_PHUT_DAO" "${thu_them[@]}" || rc=$?
if [ "$rc" -eq 2 ]; then
  echo "Thiếu sổ nguồn hoặc mục lục chống trùng -> dừng, không đẩy gì." >&2
  exit 2
fi
if [ "$chi_liet_ke_flag" -eq 1 ]; then
  echo "Chế độ CHI_LIET_KE=1: bỏ qua OCR và đẩy Drive."
  exit "$rc"
fi
mkdir -p "$ngay_dir"

echo "== 3. OCR (tệp mới hôm nay + tồn + PDF nghiên cứu OA + PDF tạp chí VN)"
"$PY" "$DIR/ocr_tai_lieu.py" "$ngay_dir" "$GOC/cho_ocr" "$GOC/nghien_cuu" "$GOC/nghien_cuu_vn" --ket-qua "$GOC/bao_cao/$hom_nay-ocr.json"

# Cập nhật so_trang, co_chu, duong_drive vào mục lục sau bước OCR
"$PY" - "$DIR" "$GOC/muc_luc_server.jsonl" "$GOC/bao_cao/$hom_nay-ocr.json" "$GOC" <<'EOF'
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import dao_tai_lieu as bot
n = bot.cap_nhat_muc_luc_sau_ocr(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]))
print(f"   cập nhật mục lục sau OCR: {n} trường")
EOF

# Tồn đã OCR xong -> gom theo cấu trúc <ngày>/<nguồn>/ để đẩy tệp rời vào tai_lieu/
da_xong_ton=()
ton_dir="$GOC/tai_lieu_ton"
mkdir -p "$ton_dir"
while IFS= read -r -d '' f; do
  txt="${f%.pdf}.txt"
  [ -f "$txt" ] || continue
  rel="${f#"$GOC/cho_ocr/"}"
  dich="$ton_dir/$(dirname "$rel")"
  mkdir -p "$dich"
  mv "$f" "$txt" "$dich/"
  [ -f "${f%.pdf}_ocr.pdf" ] && mv "${f%.pdf}_ocr.pdf" "$dich/"
  da_xong_ton+=("$rel")
done < <(find "$GOC/cho_ocr" -name '*.pdf' ! -name '*_ocr.pdf' -print0)

# Tệp mới chưa kịp OCR (vượt trần) -> đưa vào _cho_ocr cho đêm sau
while IFS= read -r -d '' f; do
  [ -f "${f%.pdf}.txt" ] && continue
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

echo "== 4. Đẩy Drive (tệp rời: tai_lieu/<ngày>/<nguồn>/ và nghien_cuu/<năm>/)"
co_day=0
if [ -n "$(find "$ngay_dir" -type f | head -1)" ]; then
  rclone copy "$ngay_dir" "$REMOTE/tai_lieu/$hom_nay/"
  echo "   đã đẩy văn bản rời vào tai_lieu/$hom_nay/"
  co_day=1
fi
if [ -n "$(find "$ton_dir" -type f | head -1)" ]; then
  rclone copy "$ton_dir" "$REMOTE/tai_lieu/"
  echo "   đã đẩy văn bản tồn sau OCR vào tai_lieu/"
  co_day=1
fi
if [ -n "$(find "$GOC/nghien_cuu" -type f | head -1)" ]; then
  rclone copy "$GOC/nghien_cuu" "$REMOTE/nghien_cuu/"
  echo "   đã đẩy nghiên cứu vào nghien_cuu/"
  co_day=1
fi
if [ -n "$(find "$GOC/nghien_cuu_vn" -type f | head -1)" ]; then
  rclone copy "$GOC/nghien_cuu_vn" "$REMOTE/nghien_cuu_vn/"
  echo "   đã đẩy tạp chí VN vào nghien_cuu_vn/"
  co_day=1
fi
if [ "$co_day" -eq 0 ]; then
  echo "   không có tệp mới"
fi

echo "== 5. Đẩy trạng thái"
# bản tin kèm giờ chạy: chạy tay nhiều lần trong ngày không ghi đè nhau
gio=$(date +%H%M)
mv "$GOC/bao_cao/$hom_nay.md" "$GOC/bao_cao/$hom_nay-$gio.md"
mv "$GOC/bao_cao/$hom_nay-ocr.json" "$GOC/bao_cao/$hom_nay-$gio-ocr.json"
for f in muc_luc_server.jsonl trang_thai_trang.json nghien_cuu.jsonl trang_thai_nghien_cuu.json; do
  [ -f "$GOC/$f" ] && rclone copy "$GOC/$f" "$REMOTE/_trang_thai/"
done
rclone copy "$GOC/bao_cao" "$REMOTE/_trang_thai/bao_cao"
for rel in "${da_xong_ton[@]+"${da_xong_ton[@]}"}"; do
  rclone deletefile "$REMOTE/_cho_ocr/$rel" || true
done
echo "   xóa khỏi hàng chờ OCR: ${#da_xong_ton[@]} tệp"
echo "Xong. Bản tin: _trang_thai/bao_cao/$hom_nay-$gio.md"
