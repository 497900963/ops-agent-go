#!/usr/bin/env bash
# ops-agent 用户级安装器：macOS / Linux / WSL。
#
# 用法：
#   curl -fsSL https://.../install.sh | bash
#   curl -fsSL https://.../install.sh | bash -s -- --version 0.1.0
#
# 说明：
# - 只装 CLI（uv tool install），不注册 systemd/launchd；Linux 服务器常驻用 deploy/install.sh。
# - 页面（ops_agent/static）随 wheel 分发，运行期不需要 Node。
# - 默认装到 uv 的 tool bin（通常是 ~/.local/bin），不 sudo；数据默认在 ~/.ops-agent。
set -euo pipefail

REPO="${OPS_AGENT_REPO:-497900963/ops-agent}"
VERSION="${OPS_AGENT_VERSION:-}"
BASE_URL="${OPS_AGENT_BASE_URL:-}"
WHEEL_FILE="${OPS_AGENT_WHEEL:-}"
NO_INIT=0
NO_ADMIN=0
ADMIN_USER="${OPS_AGENT_ADMIN_USER:-admin}"
ADMIN_PASSWORD="${OPS_AGENT_ADMIN_PASSWORD:-}"
ADMIN_TENANT_ID="${OPS_AGENT_ADMIN_TENANT_ID:-}"
ADMIN_DONE=0
INIT_OK=0

# 密码只走 stdin，不留在环境里给后续子进程继承。
unset OPS_AGENT_ADMIN_PASSWORD
if [ "${OPS_AGENT_NO_ADMIN:-0}" = "1" ]; then
  NO_ADMIN=1
fi

usage() {
  cat <<'EOF'
ops-agent 用户级安装器（macOS / Linux / WSL）

用法：
  curl -fsSL https://.../install.sh | bash
  curl -fsSL https://.../install.sh | bash -s -- --version 0.1.0

选项：
  --version VERSION   指定版本（默认取 GitHub 最新 release）
  --base-url URL      wheel/SHA256SUMS 所在目录（自托管时用，需配合 --version）
  --wheel PATH        本地 wheel（离线/开发测试）
  --no-init           不执行 ops-agent init-db（也不会创建 admin）
  --admin-user NAME   管理员登录名，默认 admin
  --admin-tenant-id ID 可选：把管理员挂到已有租户
  --no-admin          不自动创建管理员
  -h, --help          显示帮助

环境变量：
  OPS_AGENT_REPO       GitHub 仓库，默认 497900963/ops-agent
  OPS_AGENT_VERSION    同 --version
  OPS_AGENT_BASE_URL   同 --base-url
  OPS_AGENT_WHEEL      同 --wheel
  OPS_AGENT_CACHE      wheel 缓存目录，默认 ~/.cache/ops-agent
  OPS_AGENT_ADMIN_USER 管理员登录名，默认 admin
  OPS_AGENT_ADMIN_PASSWORD 管理员密码（不设则终端交互输入）
  OPS_AGENT_ADMIN_TENANT_ID 可选租户 id
  OPS_AGENT_NO_ADMIN=1 跳过管理员创建

安装后：
  ops-agent serve
EOF
}

info() { printf '[ops-agent] %s\n' "$*"; }
warn() { printf '[ops-agent] WARNING: %s\n' "$*" >&2; }
die() { printf '[ops-agent] ERROR: %s\n' "$*" >&2; exit 1; }

create_admin() {
  local tool_dir tool_py db_path admin_exists
  tool_dir="$(uv tool dir 2>/dev/null)" || {
    warn "无法定位 uv tool 目录，跳过 admin 创建"
    return 0
  }
  tool_py="$tool_dir/ops-agent/bin/python"
  if [ ! -x "$tool_py" ]; then
    warn "找不到安装环境的 Python：${tool_py}；跳过 admin 创建"
    return 0
  fi

  db_path="$("$tool_py" -c 'from ops_agent.config import db_path; print(db_path())' 2>/dev/null)" || {
    warn "无法解析数据库路径，跳过 admin 创建"
    return 0
  }
  [ -n "$db_path" ] || {
    warn "数据库路径为空，跳过 admin 创建"
    return 0
  }

  admin_exists="$("$tool_py" - "$db_path" "$ADMIN_USER" <<'PY'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
try:
    row = con.execute(
        "SELECT 1 FROM users WHERE username = ?", (sys.argv[2],)
    ).fetchone()
    print("1" if row else "0")
finally:
    con.close()
PY
)" || {
    warn "无法检查 admin 是否存在，跳过创建"
    return 0
  }

  if [ "$admin_exists" = "1" ]; then
    info "管理员已存在，跳过：${ADMIN_USER}（不会重置密码）"
    ADMIN_DONE=1
    return 0
  fi

  local -a create_args=(create-user --username "$ADMIN_USER" --db "$db_path")
  if [ -n "$ADMIN_TENANT_ID" ]; then
    create_args+=(--tenant-id "$ADMIN_TENANT_ID")
  fi

  if [ -n "$ADMIN_PASSWORD" ]; then
    info "创建管理员：$ADMIN_USER"
    if printf '%s\n' "$ADMIN_PASSWORD" | \
      "$tool_py" -m ops_agent.cli "${create_args[@]}" --password-stdin; then
      ADMIN_DONE=1
    else
      warn "管理员创建失败；请手动执行 create-user"
    fi
    return 0
  fi

  if [ -r /dev/tty ]; then
    info "创建管理员：${ADMIN_USER}（请输入两次密码）"
    if "$tool_py" -m ops_agent.cli "${create_args[@]}" < /dev/tty; then
      ADMIN_DONE=1
    else
      warn "管理员创建失败；请手动执行 create-user"
    fi
  else
    warn "没有终端且未设置 OPS_AGENT_ADMIN_PASSWORD，跳过 admin 创建"
  fi
  return 0
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --version)
      [ "$#" -ge 2 ] || die "--version 需要参数"
      VERSION="$2"
      shift 2
      ;;
    --version=*)
      VERSION="${1#*=}"
      shift
      ;;
    --base-url)
      [ "$#" -ge 2 ] || die "--base-url 需要参数"
      BASE_URL="$2"
      shift 2
      ;;
    --base-url=*)
      BASE_URL="${1#*=}"
      shift
      ;;
    --wheel)
      [ "$#" -ge 2 ] || die "--wheel 需要参数"
      WHEEL_FILE="$2"
      shift 2
      ;;
    --wheel=*)
      WHEEL_FILE="${1#*=}"
      shift
      ;;
    --no-init)
      NO_INIT=1
      shift
      ;;
    --admin-user)
      [ "$#" -ge 2 ] || die "--admin-user 需要参数"
      ADMIN_USER="$2"
      shift 2
      ;;
    --admin-user=*)
      ADMIN_USER="${1#*=}"
      shift
      ;;
    --admin-tenant-id)
      [ "$#" -ge 2 ] || die "--admin-tenant-id 需要参数"
      ADMIN_TENANT_ID="$2"
      shift 2
      ;;
    --admin-tenant-id=*)
      ADMIN_TENANT_ID="${1#*=}"
      shift
      ;;
    --no-admin)
      NO_ADMIN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（--help 查看用法）"
      ;;
  esac
done

VERSION="${VERSION#v}"
[ -n "$ADMIN_USER" ] || ADMIN_USER="admin"

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) die "只支持 macOS/Linux/WSL；Windows 请用 install.ps1" ;;
esac

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [ -z "$WHEEL_FILE" ] && [ -z "$VERSION" ]; then
  [ -z "$BASE_URL" ] || die "使用 --base-url 时需要同时指定 --version"
  command -v curl >/dev/null 2>&1 || die "需要 curl 查询 release"
  info "解析最新 release..."
  API_URL="https://api.github.com/repos/$REPO/releases/latest"
  JSON="$(curl -fsSL --connect-timeout 5 --max-time 15 \
    -H 'Accept: application/vnd.github+json' "$API_URL")" \
    || die "无法读取 ${API_URL}；请先发布 release，或设置 OPS_AGENT_VERSION"
  VERSION="$(printf '%s' "$JSON" \
    | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"v\{0,1\}\([^"]*\)".*/\1/p' \
    | head -n1)"
  [ -n "$VERSION" ] || die "release JSON 里没有 tag_name；请设置 OPS_AGENT_VERSION"
fi

if [ -z "$WHEEL_FILE" ]; then
  [ -n "$VERSION" ] || die "使用 --base-url 时需要同时指定 --version"
  WHEEL="ops_agent-${VERSION}-py3-none-any.whl"
  if [ -z "$BASE_URL" ]; then
    BASE_URL="https://github.com/$REPO/releases/download/v$VERSION"
  fi
  BASE_URL="${BASE_URL%/}"

  command -v curl >/dev/null 2>&1 || die "需要 curl 下载 wheel"
  info "下载 $WHEEL ..."
  curl -fsSL --connect-timeout 10 --max-time 120 \
    "$BASE_URL/$WHEEL" -o "$TMP/$WHEEL" \
    || die "下载失败：$BASE_URL/$WHEEL"
  curl -fsSL --connect-timeout 10 --max-time 30 \
    "$BASE_URL/SHA256SUMS" -o "$TMP/SHA256SUMS" \
    || die "下载失败：$BASE_URL/SHA256SUMS"

  grep -E "[ *]${WHEEL}\$" "$TMP/SHA256SUMS" > "$TMP/sums" \
    || die "SHA256SUMS 里没有 $WHEEL"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$TMP" && sha256sum -c sums) || die "wheel SHA256 校验失败"
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$TMP" && shasum -a 256 -c sums) || die "wheel SHA256 校验失败"
  else
    die "需要 sha256sum 或 shasum"
  fi

  CACHE="${OPS_AGENT_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/ops-agent}"
  mkdir -p "$CACHE"
  mv "$TMP/$WHEEL" "$CACHE/$WHEEL"
  WHEEL_FILE="$CACHE/$WHEEL"
fi

[ -f "$WHEEL_FILE" ] || die "wheel 不存在：$WHEEL_FILE"

if ! command -v uv >/dev/null 2>&1; then
  info "安装 uv..."
  command -v curl >/dev/null 2>&1 || die "需要 curl 安装 uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
command -v uv >/dev/null 2>&1 || die "uv 安装失败；请手动安装：https://docs.astral.sh/uv/"

info "安装 ops-agent..."
uv tool install --force "$WHEEL_FILE"
export PATH="$HOME/.local/bin:$PATH"

if command -v ops-agent >/dev/null 2>&1; then
  ops-agent --version
  if [ "$NO_INIT" -eq 0 ]; then
    ops-agent init-db
    INIT_OK=1
  fi
else
  warn "ops-agent 不在 PATH；请把 $HOME/.local/bin 加入 PATH"
fi

if [ "$INIT_OK" -eq 1 ] && [ "$NO_ADMIN" -eq 0 ]; then
  create_admin
fi

ADMIN_CMD="ops-agent create-user --username $ADMIN_USER"
if [ -n "$ADMIN_TENANT_ID" ]; then
  ADMIN_CMD="$ADMIN_CMD --tenant-id $ADMIN_TENANT_ID"
fi

cat <<EOF

安装完成。
然后打开 http://127.0.0.1:8000
EOF

if [ "$ADMIN_DONE" -eq 1 ]; then
  printf '管理员：%s 已就绪（已有账号不会重置密码）\n' "$ADMIN_USER"
  cat <<'EOF'
下一步：
  ops-agent serve
EOF
else
  cat <<EOF
下一步：
  $ADMIN_CMD
  ops-agent serve
EOF
fi

cat <<'EOF'

说明：页面和 /opsapi 由同一个进程提供；运行期不需要 Node。
Linux 服务器常驻（systemd）请用仓库里的 deploy/install.sh。
EOF

if ! command -v ops-agent >/dev/null 2>&1; then
  cat <<EOF

当前 shell 先执行：
  export PATH="$HOME/.local/bin:\$PATH"
EOF
fi
