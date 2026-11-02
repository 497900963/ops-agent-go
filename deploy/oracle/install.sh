#!/usr/bin/env bash
# Oracle 服务器上的公开安装入口。
#
# 这个脚本只做两件事：
# 1. 把 wheel 下载地址固定到本机 /ops-agent/download/；
# 2. 调用仓库里真正的 install.sh（保留它的校验、uv 安装和 admin 创建逻辑）。
#
# 用户仍然可以用 OPS_AGENT_VERSION / OPS_AGENT_ADMIN_PASSWORD 覆盖默认值。
set -euo pipefail

BASE_URL="${OPS_AGENT_BASE_URL:-https://wworacle.haren.app:8443/ops-agent/download}"
VERSION="${OPS_AGENT_VERSION:-0.1.5}"

export OPS_AGENT_BASE_URL="$BASE_URL"
export OPS_AGENT_VERSION="$VERSION"

curl -fsSL "$BASE_URL/install.sh" | bash
