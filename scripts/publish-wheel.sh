#!/usr/bin/env bash
# 发布 wheel 到本机公开下载目录（nginx 8443 /ops-agent/download）。
#
# 为什么要有这个脚本：2026-10-31 两次安装失败都是因为**换了 wheel 却没重算 SHA256SUMS**，
# 安装器的校验把新包判成「被篡改」。发布是三步一体（拷包 → 重算校验 → 清旧包），
# 手敲任何一步漏了都会让用户装不上。
set -euo pipefail

DEST="${1:-/var/www/ops-agent/download}"
WHEEL="$(ls -t dist/ops_agent-*.whl 2>/dev/null | head -1)"
[ -n "$WHEEL" ] || { echo "dist/ 里没有 wheel，先跑 uv build" >&2; exit 1; }

SUDO=""
[ -w "$DEST" ] || SUDO="sudo -n"

$SUDO cp "$WHEEL" "$DEST/"
$SUDO cp install.sh "$DEST/install.sh"
$SUDO chmod 644 "$DEST/$(basename "$WHEEL")" "$DEST/install.sh"

# 只保留当前版本，旧 wheel 留着会让「版本钉错」变成静默装旧包
for old in "$DEST"/ops_agent-*.whl; do
  [ "$(basename "$old")" = "$(basename "$WHEEL")" ] && continue
  $SUDO rm -f "$old" && echo "已删除旧包 $(basename "$old")"
done

# SHA256SUMS 必须与当前包同步（安装器按它校验）
( cd "$DEST" && $SUDO bash -c "sha256sum $(basename "$WHEEL") > SHA256SUMS" )
echo "已发布 $(basename "$WHEEL") 到 $DEST"
cat "$DEST/SHA256SUMS" 2>/dev/null || $SUDO cat "$DEST/SHA256SUMS"
