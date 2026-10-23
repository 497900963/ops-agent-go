#!/usr/bin/env bash
# 构建前端静态产物：web/ (Next.js) → ops_agent/static/。
#
# 只在**构建时**用 Node（npm ci + next build，output: 'export'）；
# 运行期由 FastAPI 单进程直接 serve 打包进 wheel 的静态文件，没有 Node 常驻进程。
# 依据：docs/垂直Agent数据库-SQLite模式.md §打包。
#
# 用法：./scripts/build_web.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEB_DIR="$ROOT/web"
OUT_DIR="$ROOT/ops_agent/static"

if [ ! -d "$WEB_DIR" ]; then
  echo "[build_web] 前端工程不存在：$WEB_DIR" >&2
  echo "[build_web] 前端骨架卡负责建 web/（Next.js，next.config 里 output: 'export'）；" >&2
  echo "[build_web] 当前 ops_agent/static/ 里是占位页，后端与接口不受影响。" >&2
  exit 1
fi

cd "$WEB_DIR"
if [ -f package-lock.json ]; then npm ci; else npm install; fi
npm run build

# static export 的产物目录（next build 后默认是 out/）
if [ ! -f "$WEB_DIR/out/index.html" ]; then
  echo "[build_web] 没找到 $WEB_DIR/out/index.html：确认 next.config 设了 output: 'export'" >&2
  exit 1
fi

rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR"
cp -R "$WEB_DIR/out/." "$OUT_DIR/"

echo "[build_web] 完成：$OUT_DIR"
