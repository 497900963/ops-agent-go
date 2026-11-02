#!/usr/bin/env bash
# ops-agent SQLite 版一条命令部署（systemd）。
#
# 用法：
#   sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
#   sudo ./deploy/install.sh --wheel /tmp/ops_agent-0.1.0-py3-none-any.whl \
#       --host 0.0.0.0 --port 8000
#
# 非交互建管理员（CI 用；密码由环境注入，不要写进命令行/仓库）：
#   read -r -s -p 'admin password: ' OPS_AGENT_ADMIN_PASSWORD; echo
#   export OPS_AGENT_ADMIN_PASSWORD
#   sudo --preserve-env=OPS_AGENT_ADMIN_PASSWORD ./deploy/install.sh --wheel ...
#
# 说明：
# - 默认直接 HTTP 暴露 8000（不管证书）；生产请加防火墙或反向代理。
# - 重复执行是升级：保留已有 db / env / 管理员，只替换代码并重启。
# - 不负责安装 Caddy/Nginx；TLS 由反向代理负责。
# - 默认装 CPU 版 torch（PyTorch CPU wheel 索引，venv 约 978M）；GPU 机器设
#   OPS_AGENT_TORCH=cuda 才回 PyPI 版（带 CUDA 运行时，约 5.5G）。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

SERVICE_NAME="ops-agent"
SERVICE_USER="opsagent"
APP_DIR="/opt/ops-agent"
DATA_DIR="/var/lib/ops-agent"
ENV_DIR="/etc/ops-agent"
ENV_FILE="$ENV_DIR/ops-agent.env"
UNIT_DIR="/etc/systemd/system"
UNIT_FILE="$UNIT_DIR/$SERVICE_NAME.service"

BIND_HOST="0.0.0.0"
PORT="8000"
WHEEL=""
TORCH="${OPS_AGENT_TORCH:-cpu}"
TORCH_INDEX_URL="${OPS_AGENT_TORCH_INDEX:-}"
TENANT_NAME="default"
ADMIN_USER="admin"
FORCE=0
NO_START=0

# 先把管理员密码收进普通变量并从环境里删掉，避免被 init-db/pip 等子进程继承。
ADMIN_PASSWORD="${OPS_AGENT_ADMIN_PASSWORD:-}"
unset OPS_AGENT_ADMIN_PASSWORD

usage() {
  cat <<'EOF'
ops-agent SQLite 一条命令部署（systemd）

用法：
  sudo ./deploy/install.sh [选项]

选项：
  --wheel PATH           wheel 路径；省略时自动找 dist/ops_agent-*.whl
  --torch BACKEND        torch 后端，默认 cpu（venv 约 978M）：
                           cpu     PyTorch CPU wheel 索引（默认，纯 CPU 机器）
                           cuda    PyPI 版，自带 CUDA 运行时（约 5.5G）
                           cu126   指定 CUDA 版本的 PyTorch wheel 索引（如 cu121 / cu126 / cu128）
                           rocm6.3 AMD ROCm wheel 索引
                           auto    同 cuda
  --torch-index URL      直接用自定义 torch 索引（覆盖 --torch 推导的地址，内网镜像用）
  --host ADDR            监听地址，默认 0.0.0.0（直接 HTTP 访问）
  --port PORT            监听端口，默认 8000
  --data-dir PATH        数据目录，默认 /var/lib/ops-agent
  --app-dir PATH         安装目录，默认 /opt/ops-agent
  --user NAME            系统用户，默认 opsagent
  --tenant-name NAME     首次建租户的名字，默认 default
  --admin-username NAME  首次建管理员的名字，默认 admin
  --force                同版本也强制重装 wheel
  --no-start             只安装，不启动 systemd（调试/容器用）
  -h, --help             显示本帮助

环境变量：
  OPS_AGENT_ADMIN_PASSWORD  非交互建管理员；由 CI/secret 注入，不要写进命令行/仓库
  OPS_AGENT_TORCH           同 --torch，默认 cpu
  OPS_AGENT_TORCH_INDEX     同 --torch-index

示例：
  sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
  sudo ./deploy/install.sh --wheel /tmp/ops_agent-0.1.0-py3-none-any.whl \
      --host 127.0.0.1 --port 8000

默认访问（无证书）：
  http://<服务器IP>:8000/opsapi/docs
EOF
}

info() { printf '[ops-agent] %s\n' "$*"; }
warn() { printf '[ops-agent] WARNING: %s\n' "$*" >&2; }
die() { printf '[ops-agent] ERROR: %s\n' "$*" >&2; exit 1; }
require_value() { [ "$#" -ge 2 ] || die "$1 需要参数"; }
ensure_env_key() {
  key="$1"
  value="$2"
  grep -q "^${key}=" "$ENV_FILE" || printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
}
strip_trailing_slashes() {
  p="$1"
  while [ "${p%/}" != "$p" ]; do p="${p%/}"; done
  printf '%s' "$p"
}
reject_dot_components() {
  case "/$1/" in
    */../*|*/./*) die "路径不能包含 . 或 .. 组件：$1" ;;
  esac
}

# ---------------------------------------------------------------- 参数解析

while [ "$#" -gt 0 ]; do
  case "$1" in
    --wheel) require_value "$@"; WHEEL="$2"; shift 2 ;;
    --torch) require_value "$@"; TORCH="$2"; shift 2 ;;
    --torch-index) require_value "$@"; TORCH_INDEX_URL="$2"; shift 2 ;;
    --host) require_value "$@"; BIND_HOST="$2"; shift 2 ;;
    --port) require_value "$@"; PORT="$2"; shift 2 ;;
    --data-dir) require_value "$@"; DATA_DIR="$2"; shift 2 ;;
    --app-dir) require_value "$@"; APP_DIR="$2"; shift 2 ;;
    --user) require_value "$@"; SERVICE_USER="$2"; shift 2 ;;
    --tenant-name) require_value "$@"; TENANT_NAME="$2"; shift 2 ;;
    --admin-username) require_value "$@"; ADMIN_USER="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --no-start) NO_START=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数：$1（--help 查看用法）" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "请用 root 运行：sudo $0 --wheel ..."
[ -n "$SERVICE_USER" ] || die "--user 不能为空"
[ "$SERVICE_USER" != "root" ] || die "--user 不能是 root（服务不应以 root 运行）"
[ -n "$BIND_HOST" ] || die "--host 不能为空"
case "$SERVICE_USER" in
  -*|*[!A-Za-z0-9_-]*) die "--user 含非法字符：$SERVICE_USER" ;;
esac
case "$BIND_HOST" in
  -*|*[!A-Za-z0-9.:_-]*) die "--host 含非法字符：$BIND_HOST" ;;
esac
case "$APP_DIR" in
  *[[:space:]]*) die "--app-dir 不能包含空白字符：$APP_DIR" ;;
esac
case "$DATA_DIR" in
  *[[:space:]]*) die "--data-dir 不能包含空白字符：$DATA_DIR" ;;
esac
[ -n "$TENANT_NAME" ] || die "--tenant-name 不能为空"
[ -n "$ADMIN_USER" ] || die "--admin-username 不能为空"
case "$PORT" in
  ''|*[!0-9]*) die "--port 必须是数字：$PORT" ;;
esac
PORT="$((10#$PORT))"
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "--port 超出范围：$PORT"
if [ "$PORT" -lt 1024 ]; then
  warn "端口 $PORT < 1024，非 root 服务可能无法绑定；建议用 8000 或加 CAP_NET_BIND_SERVICE"
fi
APP_DIR="$(strip_trailing_slashes "$APP_DIR")"
DATA_DIR="$(strip_trailing_slashes "$DATA_DIR")"
case "$APP_DIR" in /*) ;; *) die "--app-dir 必须是绝对路径：$APP_DIR" ;; esac
case "$DATA_DIR" in /*) ;; *) die "--data-dir 必须是绝对路径：$DATA_DIR" ;; esac
reject_dot_components "$APP_DIR"
reject_dot_components "$DATA_DIR"
case "$APP_DIR" in /root/*) die "--app-dir 不能位于 /root 下（服务用户无法访问）" ;; esac
case "$DATA_DIR" in /root/*) die "--data-dir 不能位于 /root 下（服务用户无法访问）" ;; esac
for path in "$APP_DIR" "$DATA_DIR"; do
  case "$path" in
    /|/opt|/usr|/var|/var/lib|/etc|/home|/root)
      die "拒绝把系统目录当成安装/数据目录：$path" ;;
  esac
done

# 默认找仓库里最新的 wheel
if [ -z "$WHEEL" ]; then
  for candidate in "$REPO_ROOT"/dist/ops_agent-*.whl; do
    [ -f "$candidate" ] || continue
    if [ -z "$WHEEL" ] || [ "$candidate" -nt "$WHEEL" ]; then
      WHEEL="$candidate"
    fi
  done
fi
[ -n "$WHEEL" ] || die "找不到 wheel；先 uv build，或用 --wheel 指定"
[ -f "$WHEEL" ] || die "wheel 不存在：$WHEEL"
WHEEL="$(cd "$(dirname "$WHEEL")" && pwd)/$(basename "$WHEEL")"

if [ "$NO_START" -eq 0 ]; then
  command -v systemctl >/dev/null 2>&1 || die "没有 systemd（systemctl）；调试可加 --no-start"
fi
command -v python3 >/dev/null 2>&1 || die "找不到 python3"
PYTHON_BIN="$(command -v python3)"
"$PYTHON_BIN" - <<'PY' || die "需要 Python >= 3.10"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY

# ---------------------------------------------------------------- torch 后端
#
# pip 没有 uv 的 --torch-backend 开关，等价做法是先把 torch 从 PyTorch 官方
# wheel 索引装进 venv，后面装 ops-agent wheel 时 torch 已满足，pip 就不会再去
# PyPI 拉带 CUDA 运行时的那份（实测 venv 5.5G vs 978M）。
#
# 注意：download.pytorch.org 的 wheel 版本号带本地段（2.8.0+cpu），按 PEP 440
# 排序高于 PyPI 同版本的 2.8.0，所以 --index-url 加 --extra-index-url pypi 时
# pip 选到的一定是 CPU 那份；装完下面还做一次自检兜底。

TORCH_LC="$(printf '%s' "$TORCH" | tr '[:upper:]' '[:lower:]')"
case "$TORCH_LC" in
  ""|cpu) TORCH_BACKEND="cpu" ;;
  cuda|auto) TORCH_BACKEND="auto" ;;
  cu[0-9]*|rocm[0-9]*) TORCH_BACKEND="$TORCH_LC" ;;
  xpu)
    die "--torch xpu 部署脚本不支持（pip 没有统一 xpu 索引）；用 OPS_AGENT_TORCH_INDEX 指定镜像，或改用仓库根的 install.sh（uv --torch-backend xpu）"
    ;;
  *)
    die "--torch 只支持 cpu（默认）、cuda、cu126、rocm6.3 或 auto：$TORCH"
    ;;
esac

if [ -z "$TORCH_INDEX_URL" ]; then
  case "$TORCH_BACKEND" in
    auto) TORCH_INDEX_URL="" ;;
    cpu) TORCH_INDEX_URL="https://download.pytorch.org/whl/cpu" ;;
    *) TORCH_INDEX_URL="https://download.pytorch.org/whl/${TORCH_BACKEND}" ;;
  esac
fi
while [ "${TORCH_INDEX_URL%/}" != "$TORCH_INDEX_URL" ]; do
  TORCH_INDEX_URL="${TORCH_INDEX_URL%/}"
done

# 已有环境文件时，以文件里的 db/data 路径为准（重复执行/升级不跑偏）
if [ -f "$ENV_FILE" ]; then
  info "使用已有环境文件：$ENV_FILE"
  EXISTING_DB="$(sed -n 's/^OPS_AGENT_DB=//p' "$ENV_FILE" | tail -n 1)"
  EXISTING_DATA="$(sed -n 's/^OPS_AGENT_DATA_DIR=//p' "$ENV_FILE" | tail -n 1)"
  if [ -n "$EXISTING_DB" ]; then DB="$EXISTING_DB"; else DB="$DATA_DIR/ops-agent.db"; fi
  if [ -n "$EXISTING_DATA" ]; then DATA_DIR="$EXISTING_DATA"; fi
else
  DB="$DATA_DIR/ops-agent.db"
fi
DATA_DIR="$(strip_trailing_slashes "$DATA_DIR")"
case "$DB" in /*) ;; *) die "OPS_AGENT_DB 必须是绝对路径：$DB" ;; esac
case "$DB" in *[[:space:]]*) die "OPS_AGENT_DB 不能包含空白字符：$DB" ;; esac
case "$DATA_DIR" in /*) ;; *) die "OPS_AGENT_DATA_DIR 必须是绝对路径：$DATA_DIR" ;; esac
case "$DATA_DIR" in *[[:space:]]*) die "OPS_AGENT_DATA_DIR 不能包含空白字符：$DATA_DIR" ;; esac
reject_dot_components "$DB"
reject_dot_components "$DATA_DIR"
case "$DATA_DIR" in /root/*) die "OPS_AGENT_DATA_DIR 不能位于 /root 下：$DATA_DIR" ;; esac
case "$DATA_DIR" in
  /|/opt|/usr|/var|/var/lib|/etc|/home|/root)
    die "拒绝把系统目录当成数据目录：$DATA_DIR" ;;
esac
case "$DB" in
  "$DATA_DIR"/*) ;;
  *) die "OPS_AGENT_DB 必须位于 OPS_AGENT_DATA_DIR 下：$DB" ;;
esac

VENV_DIR="$APP_DIR/venv"
WHEEL_LOCAL="$APP_DIR/$(basename "$WHEEL")"

# ---------------------------------------------------------------- 用户/目录

if ! getent group "$SERVICE_USER" >/dev/null 2>&1 && \
   ! grep -q "^${SERVICE_USER}:" /etc/group; then
  info "创建系统组：$SERVICE_USER"
  groupadd --system "$SERVICE_USER"
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  info "创建系统用户：$SERVICE_USER"
  NOLOGIN="$(command -v nologin || echo /bin/false)"
  useradd --system --gid "$SERVICE_USER" --create-home \
    --home-dir "$APP_DIR" --shell "$NOLOGIN" "$SERVICE_USER"
fi

install -d -m 755 -o "$SERVICE_USER" -g "$SERVICE_USER" "$APP_DIR"
install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR"
install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$(dirname "$DB")"
install -d -m 755 -o root -g root "$ENV_DIR" "$UNIT_DIR"

PROTECT_HOME=true
case "$APP_DIR" in
  /home/*)
    PROTECT_HOME=false
    warn "APP_DIR 在 /home 下，已把 systemd ProtectHome 设为 false；更推荐 /opt"
    ;;
esac
case "$DATA_DIR" in
  /home/*|/root/*)
    PROTECT_HOME=false
    warn "DATA_DIR 在 /home 或 /root 下，已把 systemd ProtectHome 设为 false；更推荐 /var/lib"
    ;;
esac

if command -v runuser >/dev/null 2>&1; then
  as_user() { runuser -u "$SERVICE_USER" -- "$@"; }
elif command -v sudo >/dev/null 2>&1; then
  as_user() { sudo -u "$SERVICE_USER" -- "$@"; }
else
  die "需要 runuser 或 sudo 来切换用户"
fi

# ---------------------------------------------------------------- 安装 wheel

info "安装 wheel：$WHEEL"
if [ "$WHEEL" != "$WHEEL_LOCAL" ]; then
  install -m 644 -o "$SERVICE_USER" -g "$SERVICE_USER" "$WHEEL" "$WHEEL_LOCAL"
fi

if [ ! -x "$VENV_DIR/bin/python" ]; then
  info "创建 venv：$VENV_DIR"
  if ! as_user env HOME="$APP_DIR" "$PYTHON_BIN" -m venv "$VENV_DIR"; then
    die "创建 venv 失败；Debian/Ubuntu 先执行：apt-get install -y python3-venv"
  fi
fi

# --no-compile：pip 装完会顺手编译全部 .pyc（约 240M），而服务是带
# PYTHONDONTWRITEBYTECODE=1 跑的，那些 .pyc 只会被读一次性的 import 命中、永不刷新。
# uv 默认就不预编译（这就是 README 里 978M 的来源），这里跟它保持一致。
PIP_NO_COMPILE=(--no-compile)

as_user env HOME="$APP_DIR" "$VENV_DIR/bin/pip" install --upgrade pip "${PIP_NO_COMPILE[@]}"

# torch 先装：venv 里已有就复用（升级不重复下载），没有才按选定后端装。
# 版本用 importlib.metadata 读，不 import torch —— 省一次几百 MB 的 import 和它写下的 __pycache__。
torch_version() {
  as_user env HOME="$APP_DIR" "$VENV_DIR/bin/python" -c \
    'import importlib.metadata as m; print(m.version("torch"))' 2>/dev/null || true
}

TORCH_VERSION="$(torch_version)"
if [ "$TORCH_BACKEND" = "auto" ]; then
  info "torch 后端 auto（PyPI 版，自带 CUDA 运行时，venv 约 5.5G）"
elif [ -z "$TORCH_VERSION" ]; then
  if [ "$TORCH_BACKEND" = "cpu" ]; then
    info "安装 CPU 版 torch（venv 约 978M）：$TORCH_INDEX_URL"
  else
    info "安装 torch 后端 ${TORCH_BACKEND}：$TORCH_INDEX_URL"
  fi
  as_user env HOME="$APP_DIR" "$VENV_DIR/bin/pip" install torch \
    --index-url "$TORCH_INDEX_URL" --extra-index-url "https://pypi.org/simple" \
    "${PIP_NO_COMPILE[@]}" \
    || die "torch 安装失败；确认能访问 ${TORCH_INDEX_URL}，或加 --torch cuda 回 PyPI 版"
  TORCH_VERSION="$(torch_version)"
fi

if [ -n "$TORCH_VERSION" ]; then
  info "venv 里的 torch：$TORCH_VERSION"
  if [ "$TORCH_BACKEND" != "auto" ]; then
    # 官方 wheel 索引装的包版本号带本地段（2.14.1+cpu / +cu126 / +rocm6.3），PyPI 版没有。
    case "$TORCH_VERSION" in
      *"+"*) ;;
      *) warn "要求 ${TORCH_BACKEND} 后端，但 venv 里是 PyPI 版 torch ${TORCH_VERSION}（自带 CUDA 运行时，约 5.5G）；要换后端先 rm -rf ${VENV_DIR} 再重跑" ;;
    esac
  fi
else
  warn "venv 里读不到 torch 版本（sentence-transformers 依赖 torch），跳过后端自检"
fi

if [ "$FORCE" -eq 1 ]; then
  as_user env HOME="$APP_DIR" "$VENV_DIR/bin/pip" install --upgrade --force-reinstall \
    "$WHEEL_LOCAL" "${PIP_NO_COMPILE[@]}"
else
  as_user env HOME="$APP_DIR" "$VENV_DIR/bin/pip" install --upgrade "$WHEEL_LOCAL" "${PIP_NO_COMPILE[@]}"
fi
[ -x "$VENV_DIR/bin/ops-agent" ] || die "安装后找不到 $VENV_DIR/bin/ops-agent；确认 wheel 是 ops-agent"

# ---------------------------------------------------------------- 环境文件

if [ ! -f "$ENV_FILE" ]; then
  info "写环境文件：$ENV_FILE"
  cat > "$ENV_FILE" <<EOF
# ops-agent SQLite 配置；改完 systemctl restart $SERVICE_NAME
OPS_AGENT_DATA_DIR=$DATA_DIR
OPS_AGENT_DB=$DB
OPS_AGENT_COOKIE_SECURE=0
OPS_AGENT_SESSION_TTL_SECONDS=43200
EOF
  chown root:root "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi
ensure_env_key OPS_AGENT_DATA_DIR "$DATA_DIR"
ensure_env_key OPS_AGENT_DB "$DB"
ensure_env_key OPS_AGENT_COOKIE_SECURE 0
ensure_env_key OPS_AGENT_SESSION_TTL_SECONDS 43200
chown root:root "$ENV_FILE"
chmod 600 "$ENV_FILE"

# ---------------------------------------------------------------- 初始化库

# 升级时先停服务，避免 init-db / audit 校验与运行中的进程抢 SQLite 写锁。
# --no-start 是调试模式，不动已有服务。
if [ "$NO_START" -eq 0 ] && systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
  info "停止已有服务：$SERVICE_NAME"
  systemctl stop "$SERVICE_NAME"
fi

info "初始化 SQLite：$DB"
as_user env OPS_AGENT_DATA_DIR="$DATA_DIR" OPS_AGENT_DB="$DB" \
  "$VENV_DIR/bin/ops-agent" init-db
chmod 600 "$DB" 2>/dev/null || true

# 凭证加密密钥（age）：模型 API Key 与服务器凭证写库前都要用它加密，此前安装器没生成，
# 新装用户会在「添加模型」那一步撞 503「age 加密密钥不可用」。
# 必须 as_user + OPS_AGENT_DATA_DIR：密钥默认落在数据目录（$DATA_DIR/age-identity.txt），
# 用 root 跑会生成到 /root/.ops-agent，服务以 $SERVICE_USER 运行照样读不到。
# 幂等：已存在时不覆盖（覆盖等于让库里已有凭证永久解不开），所以每次升级都跑。
info "确认 age 加密密钥：$DATA_DIR/age-identity.txt"
as_user env OPS_AGENT_DATA_DIR="$DATA_DIR" OPS_AGENT_DB="$DB" \
  "$VENV_DIR/bin/ops-agent" init-age-key \
  || warn "age 密钥生成失败；添加模型/凭证会报 503。请手动执行：ops-agent init-age-key"

info "确认租户"
TENANT_ID="$(as_user env OPS_AGENT_DB="$DB" "$VENV_DIR/bin/python" - "$TENANT_NAME" <<'PY'
import os
import sqlite3
import sys

name = sys.argv[1]
con = sqlite3.connect(os.environ["OPS_AGENT_DB"])
try:
    row = con.execute("SELECT id FROM tenants ORDER BY id LIMIT 1").fetchone()
    if row is None:
        cur = con.execute(
            "INSERT INTO tenants (name, created_at) VALUES (?, datetime('now'))",
            (name,),
        )
        con.commit()
        print(cur.lastrowid)
    else:
        print(row[0])
finally:
    con.close()
PY
)"
[ -n "$TENANT_ID" ] || die "创建/查询租户失败"
info "租户 id=$TENANT_ID"

info "确认管理员：$ADMIN_USER"
ADMIN_EXISTS="$(as_user env OPS_AGENT_DB="$DB" "$VENV_DIR/bin/python" - "$ADMIN_USER" <<'PY'
import os
import sqlite3
import sys

con = sqlite3.connect(os.environ["OPS_AGENT_DB"])
try:
    row = con.execute(
        "SELECT 1 FROM users WHERE username = ?", (sys.argv[1],)
    ).fetchone()
    print("1" if row else "0")
finally:
    con.close()
PY
)"

if [ "$ADMIN_EXISTS" = "0" ]; then
  if [ -z "$ADMIN_PASSWORD" ] && [ ! -t 0 ]; then
    die "非交互环境请设置 OPS_AGENT_ADMIN_PASSWORD，或先手动执行 create-user"
  fi
  if [ -n "$ADMIN_PASSWORD" ]; then
    printf '%s\n' "$ADMIN_PASSWORD" | \
      as_user env OPS_AGENT_DATA_DIR="$DATA_DIR" OPS_AGENT_DB="$DB" \
        "$VENV_DIR/bin/ops-agent" create-user \
        --username "$ADMIN_USER" --role admin --tenant-id "$TENANT_ID" --password-stdin
  else
    as_user env OPS_AGENT_DATA_DIR="$DATA_DIR" OPS_AGENT_DB="$DB" \
      "$VENV_DIR/bin/ops-agent" create-user \
      --username "$ADMIN_USER" --role admin --tenant-id "$TENANT_ID"
  fi
  ADMIN_PASSWORD=""
else
  ADMIN_PASSWORD=""
  info "管理员已存在，跳过：$ADMIN_USER"
fi

info "安装/自检 audit_logs append-only 触发器"
as_user env OPS_AGENT_DB="$DB" "$VENV_DIR/bin/python" \
  -m ops_agent.audit_cli --db "$DB" verify

# ---------------------------------------------------------------- systemd

info "写 systemd unit：$UNIT_FILE"
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=ops-agent (FastAPI + SQLite)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV_DIR/bin/ops-agent serve --host $BIND_HOST --port $PORT
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=$PROTECT_HOME
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "$UNIT_FILE"

if [ "$NO_START" -eq 1 ]; then
  info "已跳过启动；手动执行：systemctl daemon-reload && systemctl enable --now $SERVICE_NAME"
else
  systemctl daemon-reload
  systemctl enable "$SERVICE_NAME" >/dev/null || die "systemctl enable $SERVICE_NAME 失败"
  if ! systemctl restart "$SERVICE_NAME"; then
    systemctl status "$SERVICE_NAME" --no-pager || true
    journalctl -u "$SERVICE_NAME" -n 50 --no-pager || true
    die "systemctl restart $SERVICE_NAME 失败"
  fi

  HEALTH_HOST="$BIND_HOST"
  case "$HEALTH_HOST" in
    0.0.0.0) HEALTH_HOST="127.0.0.1" ;;
    ::) HEALTH_HOST="[::1]" ;;
    *:*) HEALTH_HOST="[$HEALTH_HOST]" ;;
  esac

  info "等待健康检查：http://$HEALTH_HOST:$PORT/opsapi/health"
  OK=0
  I=0
  while [ "$I" -lt 20 ]; do
    if "$VENV_DIR/bin/python" -c \
      "import urllib.request; urllib.request.urlopen('http://$HEALTH_HOST:$PORT/opsapi/health', timeout=1)" \
      >/dev/null 2>&1; then
      OK=1
      break
    fi
    sleep 1
    I=$((I + 1))
  done

  if [ "$OK" -ne 1 ]; then
    systemctl status "$SERVICE_NAME" --no-pager || true
    journalctl -u "$SERVICE_NAME" -n 50 --no-pager || true
    die "服务启动后健康检查失败"
  fi
  info "健康检查通过"
fi

# ---------------------------------------------------------------- 输出

SERVER_IP="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+(\.[0-9]+){3}$' | head -n 1 || true)"
[ -n "$SERVER_IP" ] || SERVER_IP="<server-ip>"

case "$BIND_HOST" in
  0.0.0.0) BASE_URL="http://$SERVER_IP:$PORT" ;;
  ::) BASE_URL="http://[::1]:$PORT" ;;
  *:*) BASE_URL="http://[$BIND_HOST]:$PORT" ;;
  *) BASE_URL="http://$BIND_HOST:$PORT" ;;
esac

COOKIE_SECURE="$(sed -n 's/^OPS_AGENT_COOKIE_SECURE=//p' "$ENV_FILE" | tail -n 1 | tr '[:upper:]' '[:lower:]')"
case "$COOKIE_SECURE" in
  1|true|yes|on) ;;
  *) warn "当前是 HTTP（OPS_AGENT_COOKIE_SECURE=0），登录凭据明文传输；请用防火墙限制 $PORT 或加 TLS 反向代理" ;;
esac

if [ "$NO_START" -eq 1 ]; then
  STATUS="安装完成（未启动）"
else
  STATUS="部署完成"
fi

cat <<EOF

[ops-agent] $STATUS
  页面/接口：$BASE_URL/
  API 文档：$BASE_URL/opsapi/docs
  管理员：$ADMIN_USER
  数据库：$DB
  环境文件：$ENV_FILE
  服务日志：journalctl -u $SERVICE_NAME -f
  torch 后端：$TORCH_BACKEND${TORCH_VERSION:+（已装 $TORCH_VERSION）}

  如果 / 还是占位页：当前 wheel 没有构建 web/ 前端，接口仍可用。
  升级：sudo bash $SCRIPT_DIR/install.sh --wheel <新 wheel>
  GPU 机器要 CUDA 版 torch（约 5.5G）：sudo OPS_AGENT_TORCH=cuda bash $SCRIPT_DIR/install.sh ...
  先删 ${VENV_DIR} 再重跑才会换后端；体积参考：CPU 978M / CUDA 5.5G。
EOF
