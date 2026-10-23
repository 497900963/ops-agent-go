#!/usr/bin/env bash
# 每日备份 ops-agent 的 SQLite 库到异目录（不依赖 sqlite3 CLI，用 Python 标准库）。
#
# 用法：
#   ./scripts/backup-db.sh                      # 默认：库 ~/.ops-agent/ops-agent.db，备份到 /var/backups/ops-agent
#   ./scripts/backup-db.sh <db文件> <备份目录> [保留天数]
#   OPS_AGENT_DB=/data/ops-agent.db ./scripts/backup-db.sh
#
# 为什么不用 cp：WAL 模式下未 checkpoint 的事务还在 -wal 文件里，只 cp 主文件会丢最近写入，
# 拷到一半还可能拿到不一致的页。这里用 sqlite3 的在线备份 API（Connection.backup），
# 它在一个读事务里拷出**一致**快照，服务运行中也能安全执行。
#
# cron 示例（每天 03:30）：
#   30 3 * * * /opt/ops-agent/scripts/backup-db.sh >> /var/log/ops-agent-backup.log 2>&1
set -euo pipefail

DB="${1:-${OPS_AGENT_DB:-$HOME/.ops-agent/ops-agent.db}}"
DEST="${2:-/var/backups/ops-agent}"
KEEP_DAYS="${3:-14}"

if [ ! -f "$DB" ]; then
  echo "[backup] 数据库不存在：$DB（先跑 ops-agent init-db）" >&2
  exit 1
fi

mkdir -p "$DEST"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$DEST/ops-agent-$STAMP.db"

python3 - "$DB" "$OUT" <<'PY'
import sqlite3, sys
src_path, out_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(out_path)
with dst:
    src.backup(dst)          # 一致性快照，服务运行中安全
dst.execute("PRAGMA journal_mode=DELETE")   # 备份文件单文件自足，不依赖 -wal/-shm
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if ok != "ok":
    sys.exit(f"integrity_check 失败：{ok}")
print(f"[backup] ok -> {out_path}")
PY

# 轮转：删掉超过 KEEP_DAYS 天的备份
find "$DEST" -maxdepth 1 -name 'ops-agent-*.db' -type f -mtime "+$KEEP_DAYS" -print -delete
echo "[backup] 完成：$OUT"
