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
# - 默认只装核心（秒级、几十 MB，不拉 torch/sentence-transformers/numpy）；
#   知识库重依赖按需装：OPS_AGENT_KB=1 或 --with-kb 追加 [kb] extra（CPU 版 torch，
#   uv --torch-backend=cpu，环境约 978M）；纯 GPU 机器再设 OPS_AGENT_TORCH=cuda
#   才回 PyPI 版（带 CUDA 运行时，约 5.5G）。Intel Mac 无 torch 2.3+ 轮子，自动跳过知识库。
set -euo pipefail

REPO="${OPS_AGENT_REPO:-497900963/ops-agent}"
VERSION="${OPS_AGENT_VERSION:-}"
BASE_URL="${OPS_AGENT_BASE_URL:-}"
WHEEL_FILE="${OPS_AGENT_WHEEL:-}"
TORCH="${OPS_AGENT_TORCH:-cpu}"
MODE="${OPS_AGENT_MODE:-single}"
WITH_KB="${OPS_AGENT_KB:-0}"
NO_INIT=0
NO_ADMIN=0
RESET_PASSWORD=0
ADMIN_USER="${OPS_AGENT_ADMIN_USER:-admin}"
ADMIN_PASSWORD="${OPS_AGENT_ADMIN_PASSWORD:-}"
ADMIN_TENANT_ID="${OPS_AGENT_ADMIN_TENANT_ID:-}"
TENANT_NAME="${OPS_AGENT_TENANT_NAME:-默认客户}"
ADMIN_DONE=0
INIT_OK=0
DB_PATH=""
TOOL_PY=""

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
  --torch BACKEND     torch 后端（装知识库时生效）：cpu（默认，约 978M）、cuda（PyPI 版，
                      带 CUDA 运行时，约 5.5G）、或 uv 后端名（cu126 / rocm6.3 / xpu / auto）
  --with-kb           追加知识库重依赖（[kb] extra：torch + sentence-transformers + numpy）。
                      默认不装：核心安装几十 MB、秒级完成；Intel Mac 无 torch 新轮子会自动跳过。
  --mode MODE         产品线：single（默认，单机版）/ server（内网部署版）
  --no-init           不执行 ops-agent init-db（也不会创建 admin）
  --admin-user NAME   管理员登录名，默认 admin
  --admin-tenant-id ID 可选：把管理员挂到已有租户
  --admin-tenant-name NAME 首装时库里没有租户则自动建默认租户的名字，默认「默认客户」
  --no-admin          不自动创建管理员
  --reset-password    重置管理员密码（忘记密码时用；不新建任何子命令，也不影响正常路径）
  -h, --help          显示帮助

环境变量：
  OPS_AGENT_REPO       GitHub 仓库，默认 497900963/ops-agent
  OPS_AGENT_VERSION    同 --version
  OPS_AGENT_BASE_URL   同 --base-url
  OPS_AGENT_WHEEL      同 --wheel
  OPS_AGENT_CACHE      wheel 缓存目录，默认 ~/.cache/ops-agent
  OPS_AGENT_TORCH      同 --torch，默认 cpu
  OPS_AGENT_KB=1       同 --with-kb（追加知识库 [kb] extra；默认 0，只装核心）
  OPS_AGENT_MODE       同 --mode，默认 single（单机版：装完就能用，无需再跑初始化命令）
  OPS_AGENT_ADMIN_USER 管理员登录名，默认 admin
  OPS_AGENT_ADMIN_PASSWORD 管理员密码（不设则终端交互输入）
  OPS_AGENT_ADMIN_TENANT_ID 可选租户 id
  OPS_AGENT_TENANT_NAME 同 --admin-tenant-name
  OPS_AGENT_NO_ADMIN=1 跳过管理员创建

安装后：
  ops-agent serve
EOF
}

info() { printf '[ops-agent] %s\n' "$*"; }
warn() { printf '[ops-agent] WARNING: %s\n' "$*" >&2; }
die() { printf '[ops-agent] ERROR: %s\n' "$*" >&2; exit 1; }

resolve_tool_python() {
  # 装完后再定位 tool 环境的 Python 与数据库路径；--reset-password 也要用它们。
  local tool_dir
  tool_dir="$(uv tool dir 2>/dev/null)" || return 1
  TOOL_PY="$tool_dir/ops-agent/bin/python"
  [ -x "$TOOL_PY" ] || return 1
  DB_PATH="$("$TOOL_PY" -c 'from ops_agent.config import db_path; print(db_path())' 2>/dev/null)" || return 1
  [ -n "$DB_PATH" ]
}

write_mode_env() {
  # 把产品线写进数据目录的 env 文件：装完默认单机版（卡 t_586205e6），运维看得到、
  # 也能自己改成 server。serve 的默认值本来就已是 single（config.MODE_DEFAULT），
  # 这个文件是「装的时候选了什么」的显式记录，不需要任何额外的初始化命令。
  local data_dir
  data_dir="$(dirname "$DB_PATH")"
  mkdir -p "$data_dir" || { warn "无法创建数据目录：${data_dir}"; return 0; }
  printf 'OPS_AGENT_MODE=%s\n' "$MODE" > "$data_dir/env"
  chmod 600 "$data_dir/env" 2>/dev/null || true
  info "产品线：OPS_AGENT_MODE=${MODE}（已写入 ${data_dir}/env）"
}

count_users() {
  # 库里有多少个账号：0 就意味着装完进不了任何页面（login 会 401），必须当场喊出来。
  [ -n "$TOOL_PY" ] && [ -x "$TOOL_PY" ] || return 1
  [ -n "$DB_PATH" ] || return 1
  "$TOOL_PY" - "$DB_PATH" <<'PY'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
try:
    print(int(con.execute("SELECT COUNT(*) FROM users").fetchone()[0]))
except sqlite3.Error:
    print(-1)
finally:
    con.close()
PY
}

reset_admin_password() {
  # 忘记密码：交互式重设管理员密码。直接改 users.password_hash（PBKDF2），
  # 不加任何新的 CLI 子命令——这是安装器的一个开关，正常路径完全不受影响。
  resolve_tool_python || { warn "无法定位安装环境，跳过重置密码"; return 1; }
  [ -r /dev/tty ] || { warn "没有终端，无法交互式重置密码"; return 1; }
  info "重置管理员密码：${ADMIN_USER}"

  local pw pw2
  read -rs -p "新密码：" pw < /dev/tty || return 1
  printf "\n"
  read -rs -p "再输一次：" pw2 < /dev/tty || return 1
  printf "\n"
  [ -n "$pw" ] || { warn "密码为空，未重置"; return 1; }
  [ "$pw" = "$pw2" ] || { warn "两次输入不一致，未重置"; return 1; }

  # 密码走 stdin 进 python，不落参数、不落 env；python 脚本用 -c 传，避免 heredoc
  # 和 /dev/tty 抢 stdin。users 表没有 updated_at 列，created_at 也不能动（建号时间），
  # 所以只改 password_hash——hash_password 用库约定的迭代数，verify_password 按存下来的
  # 参数读，不需要任何迁移。
  printf '%s\n' "$pw" | "$TOOL_PY" -c '
import sqlite3
import sys

import ops_agent.auth as auth

db, username = sys.argv[1], sys.argv[2]
password = sys.stdin.readline().rstrip("\n")
con = sqlite3.connect(db)
con.execute("PRAGMA foreign_keys=ON")
try:
    cur = con.execute(
        "UPDATE users SET password_hash = ? WHERE username = ?",
        (auth.hash_password(password), username),
    )
    con.commit()
finally:
    con.close()

if cur.rowcount == 0:
    print("[ops-agent] 找不到账号 %s；先创建：ops-agent create-user --username %s"
          % (username, username), file=sys.stderr)
    sys.exit(2)
print("[ops-agent] 已重置密码：%s（登录名不变，立即生效）" % username)
' "$DB_PATH" "$ADMIN_USER"
}

ensure_tenant() {
  # 首装鸡生蛋：空库里没有租户时，create-user 要么因外键失败、要么建出未绑租户的
  # 账号（登录后看不了总览），而建租户又必须先有 admin——没有可用入口。对齐
  # deploy/install.sh 的做法：已有租户就用第一个，没有就建一个默认租户。
  # 标准输出第一行是租户 id；本次新建时第二行输出 created。失败时无输出、
  # 调用方退回旧行为（不绑租户），不让安装整体失败。
  [ -n "$TOOL_PY" ] && [ -x "$TOOL_PY" ] || return 1
  [ -n "$DB_PATH" ] || return 1
  "$TOOL_PY" - "$DB_PATH" "$TENANT_NAME" <<'PY'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
try:
    row = con.execute("SELECT id FROM tenants ORDER BY id LIMIT 1").fetchone()
    if row:
        print(row[0])
    else:
        cur = con.execute(
            "INSERT INTO tenants (name, created_at) VALUES (?, datetime('now'))",
            (sys.argv[2],),
        )
        con.commit()
        print(cur.lastrowid)
        print("created")
except sqlite3.Error:
    pass
finally:
    con.close()
PY
}

create_admin() {
  resolve_tool_python || { warn "无法定位安装环境，跳过 admin 创建"; return 0; }

  local admin_exists
  admin_exists="$("$TOOL_PY" - "$DB_PATH" "$ADMIN_USER" <<'PY'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
try:
    row = con.execute("SELECT 1 FROM users WHERE username = ?", (sys.argv[2],)).fetchone()
    print("1" if row else "0")
except sqlite3.Error:
    print("0")
finally:
    con.close()
PY
)" || {
    warn "无法检查 admin 是否存在，跳过创建"
    return 0
  }

  if [ "$admin_exists" = "1" ]; then
    info "管理员已存在，跳过创建：${ADMIN_USER}（不会重置密码）"
    # 2026-10-31 补：旧版安装器建出来的 admin 可能是 member、且没绑租户。重跑安装器
    # 不该只是跳过——顺手修好这两处，否则用户登录后看不到总览、也没有管理权限。
    local need_tenant need_role
    need_tenant=0
    need_role=0
    local probe
    probe="$("$TOOL_PY" - "$DB_PATH" "$ADMIN_USER" <<'PROBE'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
try:
    row = con.execute(
        "SELECT tenant_id, role FROM users WHERE username = ?", (sys.argv[2],)
    ).fetchone()
    print("1" if row and row[0] is None else "0")
    print("1" if row and row[1] != "admin" else "0")
except sqlite3.Error:
    print("0")
    print("0")
finally:
    con.close()
PROBE
    )"
    need_tenant="$(printf '%s\n' "$probe" | sed -n '1p')"
    need_role="$(printf '%s\n' "$probe" | sed -n '2p')"

    if [ "${need_role:-0}" = "1" ]; then
      "$TOOL_PY" - "$DB_PATH" "$ADMIN_USER" <<'FIXROLE'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
con.execute("UPDATE users SET role = 'admin' WHERE username = ?", (sys.argv[2],))
con.commit()
con.close()
FIXROLE
      info "已把 ${ADMIN_USER} 的角色修成 admin（旧版安装器建成了 member）"
    fi

    if [ "${need_tenant:-0}" = "1" ]; then
      local tenant_fix fix_id
      tenant_fix="$(ensure_tenant)" || tenant_fix=""
      if [ -n "$tenant_fix" ]; then
        fix_id="$(printf '%s\n' "$tenant_fix" | head -n1)"
        "$TOOL_PY" - "$DB_PATH" "$ADMIN_USER" "$fix_id" <<'FIXTENANT'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
con.execute(
    "UPDATE users SET tenant_id = ? WHERE username = ? AND tenant_id IS NULL",
    (int(sys.argv[3]), sys.argv[2]),
)
con.commit()
con.close()
FIXTENANT
        info "已把 ${ADMIN_USER} 绑定到租户 #${fix_id}（旧版安装器建出了未绑租户的账号）"
      else
        warn "无法补建租户；请手工执行：sqlite3 \"$DB_PATH\" \"INSERT INTO tenants(name,created_at) VALUES('默认客户',datetime('now'));\""
      fi
    fi

    ADMIN_DONE=1
    return 0
  fi

  # 没显式指定租户时先确保库里有租户可用（首装自动建默认租户），管理员直接绑上去；
  # 显式给了 --admin-tenant-id 就按给的来，不自动建。
  if [ -z "$ADMIN_TENANT_ID" ]; then
    local tenant_out
    tenant_out="$(ensure_tenant)" || tenant_out=""
    if [ -n "$tenant_out" ]; then
      ADMIN_TENANT_ID="$(printf '%s\n' "$tenant_out" | head -n1)"
      if printf '%s\n' "$tenant_out" | grep -qx 'created'; then
        info "已建默认租户：#${ADMIN_TENANT_ID} ${TENANT_NAME}"
      fi
    else
      warn "无法确认租户，管理员将不绑租户创建（登录后需先建租户再绑定）"
    fi
  fi

  # 首装账号必须是 admin：create-user 的 role 默认是 member（最小权限），
  # 漏了 --role admin 会建出「能登录但什么都不能管」的账号（2026-10-31 在 dev 实测踩到）。
  local -a create_args=(create-user --username "$ADMIN_USER" --role admin --db "$DB_PATH")
  if [ -n "$ADMIN_TENANT_ID" ]; then
    create_args+=(--tenant-id "$ADMIN_TENANT_ID")
  fi

  if [ -n "$ADMIN_PASSWORD" ]; then
    info "创建管理员：$ADMIN_USER"
    if printf '%s\n' "$ADMIN_PASSWORD" | \
      "$TOOL_PY" -m ops_agent.cli "${create_args[@]}" --password-stdin; then
      ADMIN_DONE=1
    else
      warn "管理员创建失败；请手动执行 create-user"
    fi
    return 0
  fi

  if [ -r /dev/tty ]; then
    info "创建管理员：${ADMIN_USER}（请输入两次密码）"
    if "$TOOL_PY" -m ops_agent.cli "${create_args[@]}" < /dev/tty; then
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
    --torch)
      [ "$#" -ge 2 ] || die "--torch 需要参数（cpu / cuda / cu126 / rocm6.3 / xpu / auto）"
      TORCH="$2"
      shift 2
      ;;
    --torch=*)
      TORCH="${1#*=}"
      shift
      ;;
    --with-kb)
      WITH_KB=1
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
    --admin-tenant-name)
      [ "$#" -ge 2 ] || die "--admin-tenant-name 需要参数"
      TENANT_NAME="$2"
      shift 2
      ;;
    --admin-tenant-name=*)
      TENANT_NAME="${1#*=}"
      shift
      ;;
    --no-admin)
      NO_ADMIN=1
      shift
      ;;
    --mode)
      [ "$#" -ge 2 ] || die "--mode 需要参数（single / server）"
      MODE="$2"
      shift 2
      ;;
    --mode=*)
      MODE="${1#*=}"
      shift
      ;;
    --reset-password)
      RESET_PASSWORD=1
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
[ -n "$TENANT_NAME" ] || die "默认租户名不能为空（--admin-tenant-name）"

# 产品线只认 single / server：拼错一个值最常见的后果是「想用 server 却装了 single」，
# 装完才发现没有用户管理比当场报错危险得多——所以这里直接 die，不静默降级。
case "$MODE" in
  single|server) ;;
  *) die "--mode 只接受 single / server：$MODE" ;;
esac

# torch 后端解析：默认 cpu（省约 4.5G）；cuda 回 uv 的 auto（PyPI wheel，自带 CUDA 运行时）。
# 其余值按 uv 的后端名原样透传（cu126 / rocm6.3 / xpu / auto），由 uv 自己校验。
TORCH_BACKEND="$(printf '%s' "$TORCH" | tr '[:upper:]' '[:lower:]')"
case "$TORCH_BACKEND" in
  ""|cpu) TORCH_BACKEND="cpu" ;;
  cuda) TORCH_BACKEND="auto" ;;
  auto|xpu|cu[0-9]*|rocm[0-9]*) ;;
  *) die "--torch 只支持 cpu（默认）、cuda 或 uv 后端名（cu126 / rocm6.3 / xpu / auto）：$TORCH" ;;
esac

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

# --torch-backend 是较新版本 uv 的开关；老版本 uv 没有它，退回旧行为（装 CUDA 版 torch）而不是直接失败。
TORCH_ARGS=()
if uv tool install --help 2>&1 | grep -q -- '--torch-backend'; then
  TORCH_ARGS=(--torch-backend "$TORCH_BACKEND")
else
  warn "当前 uv 版本不支持 --torch-backend，按旧行为安装（torch 会带 CUDA 运行时，约 5.5G）"
  warn "升级 uv 后重跑可省到约 978M；显式确认旧行为可设 OPS_AGENT_TORCH=cuda"
fi

if [ "${#TORCH_ARGS[@]}" -eq 0 ]; then
  info "安装 ops-agent（旧版 uv 没有 torch 后端开关，装的是 CUDA 版，环境约 5.5G）..."
elif [ "$TORCH_BACKEND" = "cpu" ]; then
  info "安装 ops-agent（CPU 版 torch，环境约 978M）..."
else
  info "安装 ops-agent（torch 后端 ${TORCH_BACKEND}，会带 CUDA 运行时，环境约 5.5G）..."
fi
# 2026-10-31 实测（用户 macOS x86_64 + Python 3.14）：uv 默认拿系统解释器建环境，
# 而 torch 没有 cp314 的轮子 → 依赖解析直接失败（"No solution found"）。
# 固定 3.12：torch 有 cp39–cp313 轮子，3.12 最稳；本机没有 3.12 时 uv 会自己下载一个。
PYTHON_PIN="${OPS_AGENT_PYTHON:-3.12}"

# 2026-10-31：Intel Mac（macOS x86_64）的 torch 轮子只到 2.2.2，2.3+ 只有 arm64。
# 不钉住版本的话 uv 会解析到 2.8/2.9（都无 x86_64 mac 轮子）→ 整包依赖解析失败。
CONSTRAINT_ARGS=()
if [ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" = "x86_64" ]; then
  CONSTRAINTS_FILE="$TMP/torch-constraints.txt"
  printf 'torch<=2.2.2\n' > "$CONSTRAINTS_FILE"
  CONSTRAINT_ARGS=(-c "$CONSTRAINTS_FILE")
  warn "检测到 Intel Mac：torch 无 2.3+ 的 x86_64 轮子，已钉 torch<=2.2.2（知识库可用，版本较旧）"
fi

# bash 3.2（macOS 自带）在 set -u 下展开空数组会报 unbound variable，用 + 保护。
if ! uv tool install --force --python "$PYTHON_PIN" ${TORCH_ARGS[@]+"${TORCH_ARGS[@]}"} ${CONSTRAINT_ARGS[@]+"${CONSTRAINT_ARGS[@]}"} "$WHEEL_FILE"; then
  warn "用 Python ${PYTHON_PIN} 安装失败，最后再试一次不指定解释器（可能因 torch 轮子缺失而失败）"
  uv tool install --force ${TORCH_ARGS[@]+"${TORCH_ARGS[@]}"} "$WHEEL_FILE"
fi
export PATH="$HOME/.local/bin:$PATH"

if command -v ops-agent >/dev/null 2>&1; then
  ops-agent --version
  if [ "$NO_INIT" -eq 0 ]; then
    ops-agent init-db
    # 凭证加密密钥（age）：模型 API Key 与服务器凭证写库前都要用它加密。此前只有 README
    # 提到要手动生成，安装器没做，新装用户会在「添加模型」那一步撞 503「age 加密密钥不可用」。
    # 幂等：已存在时不覆盖、不报错（覆盖等于让库里已有凭证永久解不开），所以每次安装都跑。
    # 失败不阻断安装，但要当场喊出来——否则又会变成「装好了，一加模型就报错」。
    if ops-agent init-age-key; then
      :
    else
      warn "age 加密密钥生成失败；添加模型/凭证会报 503。请手动执行：ops-agent init-age-key"
    fi
    INIT_OK=1
  fi
else
  warn "ops-agent 不在 PATH；请把 $HOME/.local/bin 加入 PATH"
fi

if [ "$INIT_OK" -eq 1 ] && [ "$NO_ADMIN" -eq 0 ]; then
  create_admin
fi

# --reset-password：独立的补密码路径，不影响上面任何步骤；装完（或早已装好）都能单独跑。
if [ "$RESET_PASSWORD" -eq 1 ]; then
  reset_admin_password || warn "重置密码未完成；也可以：$ADMIN_CMD 重新建一个账号"
fi

# 把产品线落到数据目录，装完就知道默认是单机版（不需要再跑任何初始化命令）。
if [ "$INIT_OK" -eq 1 ]; then
  write_mode_env
fi

# 装完库里一个账号都没有 = 打开页面只能看到登录框、永远登不进去。这条要当场喊出来，
# 而不是让人启动 serve 之后收到一串 500。
USER_COUNT="$(count_users 2>/dev/null || echo -1)"
NO_USER="1"
if [ "$USER_COUNT" != "-1" ] && [ "$USER_COUNT" != "0" ]; then
  NO_USER=0
fi

ADMIN_CMD="ops-agent create-user --username $ADMIN_USER"
if [ -n "$ADMIN_TENANT_ID" ]; then
  ADMIN_CMD="$ADMIN_CMD --tenant-id $ADMIN_TENANT_ID"
fi

cat <<EOF

安装完成。
然后打开 http://127.0.0.1:8000
EOF

if [ "$NO_USER" -eq 1 ]; then
  cat <<EOF
ERROR 数据库里还没有任何账号，$ADMIN_USER 没有创建成功。
       登录页会一直 401，页面登不进去。请先建一个账号再启动：

  $ADMIN_CMD
  ops-agent serve

忘记密码：install.sh --reset-password（或者 ops-agent create-user 再建一个）
EOF
elif [ "$ADMIN_DONE" -eq 1 ]; then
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

if [ "$TORCH_BACKEND" = "cpu" ] && [ "${#TORCH_ARGS[@]}" -gt 0 ]; then
  cat <<'EOF'
这次装的是 CPU 版 torch（环境约 978M）；GPU 机器要 CUDA 版（约 5.5G）：
  OPS_AGENT_TORCH=cuda curl -fsSL https://.../install.sh | bash
EOF
else
  cat <<EOF
这次装的是 torch 后端 ${TORCH_BACKEND}（环境约 5.5G，已带 CUDA 运行时）；纯 CPU 机器删掉环境重跑默认即可省到约 978M。
EOF
fi

if ! command -v ops-agent >/dev/null 2>&1; then
  cat <<EOF

当前 shell 先执行：
  export PATH="$HOME/.local/bin:\$PATH"
EOF
fi
