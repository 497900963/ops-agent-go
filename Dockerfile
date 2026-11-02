# syntax=docker/dockerfile:1
# ops-agent 服务器版镜像（卡 t_a3767aee）
#
# 多阶段：
#   1) web-builder    —— Node 构建 Next.js static export（只在构建期需要 Node）
#   2) wheel-builder  —— 把带前端产物的 ops_agent 打成 wheel，写 version.json
#   3) runtime        —— 精简 Python 运行期：装 wheel，无 Node，非 root 用户
#
# 运行期一个 uvicorn 进程同时出页面（/）与接口（/opsapi/），数据走 Postgres
# （OPS_AGENT_DB_URL=postgresql://...），age 私钥与录制文件落 /data 具名卷。
#
# 两个 tag（同一份 Dockerfile，靠 VARIANT 构建参数切换）：
#   docker build -t ops-agent .                          # full：含 sentence-transformers（CPU torch，≤1.5G）
#   docker build --build-arg VARIANT=slim -t ops-agent:slim .   # slim：不含 embedding，~200M，知识库不可用
#
# 禁区说明：本卡只打包，不动 ops_agent/** 业务逻辑。镜像里跑的是已落地的代码；
# Postgres 后端接线（get_store 走 PostgresStore）由前置卡负责，见 deploy/docker/README.md。

ARG PYTHON_VERSION=3.12
ARG VARIANT=full

# ---------------------------------------------------------------- web-builder
FROM node:22-bookworm-slim AS web-builder
WORKDIR /web
# 先装依赖，利用层缓存：package-lock 不变就不重跑 npm ci
COPY web/package.json web/package-lock.json ./
RUN npm ci
# 再拷源码（.dockerignore 已排除 node_modules/.next/out）
COPY web/ ./
# static export：产物在 /web/out
RUN npm run build && test -f /web/out/index.html

# -------------------------------------------------------------- wheel-builder
FROM python:${PYTHON_VERSION}-bookworm AS wheel-builder
WORKDIR /src
# version.json 的 git_sha / build_time 用 git 现场取（探针 /opsapi/version 读这份）
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# 源码（含已提交的 ops_agent/static/ 作为兜底）
COPY pyproject.toml README.md ./
COPY ops_agent/ ./ops_agent/
COPY scripts/ ./scripts/
# 用刚构建的前端产物覆盖 ops_agent/static/，保证镜像里是本次构建的页面
COPY --from=web-builder /web/out/ ./ops_agent/static/
# 构建信息写进包内（ops_agent.api.version 读这个文件，装到客户机后 git 仓库不在）
RUN set -e; \
    GIT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"; \
    BUILD_TIME="$(git log -1 --format=%cI HEAD 2>/dev/null || echo '')"; \
    PKG_VERSION="$(python -c 'import tomllib,pathlib;print(tomllib.loads(pathlib.Path("pyproject.toml").read_text("utf-8"))["project"]["version"])')"; \
    printf '{"version": "%s", "git_sha": "%s", "build_time": "%s"}\n' \
        "$PKG_VERSION" "$GIT_SHA" "$BUILD_TIME" > ops_agent/version.json
# 打 wheel（hatchling 在隔离环境里装，build-system.requires 已声明）
RUN pip install --no-cache-dir build && python -m build --wheel --outdir /wheels

# ------------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime
ARG VARIANT=full
ENV OPS_AGENT_HOST=0.0.0.0 \
    OPS_AGENT_PORT=8000 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 非 root 用户：容器以 opsagent 身份跑
RUN groupadd --system --gid 10001 opsagent \
    && useradd --system --uid 10001 --gid opsagent --home-dir /data --shell /usr/sbin/nologin opsagent

WORKDIR /app
COPY --from=wheel-builder /wheels/ /tmp/wheels/

# 装依赖。用 --find-links + 「ops-agent[server]」按名解析本地 wheel，避免
# shell 把 .whl[server] 当字符类 glob（pip 的 extras 语法走包名，不走文件路径）。
#
# full：先装 CPU 版 torch（≤1.5G），再装 wheel[server]（torch 已满足，不重复下）。
# slim：跳过 sentence-transformers 整棵树（torch/transformers/…）——知识库 embedding 不可用，
#       其余功能正常；kb.py 里 sentence_transformers 是懒导入，启动不报错，调到才抛 ImportError。
#       slim 的直接依赖清单与 pyproject [project].dependencies + [server] 同步，去掉 sentence-transformers。
RUN if [ "$VARIANT" = "slim" ]; then \
        echo "[ops-agent] slim 变体：不含 sentence-transformers，知识库（RAG）不可用" >&2; \
        pip install --no-deps --find-links /tmp/wheels "ops-agent"; \
        pip install \
            "fastapi>=0.110" "uvicorn>=0.27" "pyrage>=1.0" "sqlite-vec>=0.1.6" \
            "numpy>=1.26" "httpx>=0.27" "langgraph>=1.2" \
            "psycopg[binary]>=3.3" "psycopg-pool>=3.2"; \
    else \
        pip install torch --index-url https://download.pytorch.org/whl/cpu; \
        pip install --find-links /tmp/wheels "ops-agent[server]"; \
    fi \
    && pip cache purge || true \
    && rm -rf /root/.cache /tmp/wheels

# /data：age 私钥（age-identity.txt）、session-secret、录制文件、临时快照。
# 具名卷首次挂载时从镜像里的 /data 继承属主（opsagent），非 root 进程可写。
RUN mkdir -p /data && chown -R opsagent:opsagent /data
VOLUME ["/data"]

# 入口：先幂等建库（init-db 可重复执行，不丢数据），再起服务（exec 让 uvicorn 当 PID 1，信号干净）
COPY <<'EOF' /usr/local/bin/ops-agent-entrypoint
#!/usr/bin/env sh
set -e
# init-db 幂等：补缺的表 / 列 / 触发器，已有数据不动。失败就别起服务（不静默带病跑）。
ops-agent init-db
# 凭证加密密钥（age）：模型 API Key 与服务器凭证写库前都要用它加密。此前安装器没生成，
# 新装用户在「添加模型」那一步会撞 503「age 加密密钥不可用」。
# 幂等：/data 具名卷里已有密钥时不覆盖（覆盖等于让库里已有凭证永久解不开），只在卷为空时生成。
# 生成失败不阻断启动，但必须吵一句——否则又变成「起得来，一加模型就报错」。
ops-agent init-age-key || echo "[ops-agent] WARNING: age 密钥生成失败，添加模型/凭证会报 503" >&2
exec ops-agent serve
EOF
RUN chmod +x /usr/local/bin/ops-agent-entrypoint

USER opsagent
EXPOSE 8000

# 健康探针：/opsapi/health 免登录、不碰 db，200 即进程活着、路由已挂载。
# 用 python 标准库打，slim 运行期不装 curl。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/opsapi/health', timeout=5).status==200 else 1)" || exit 1

ENTRYPOINT ["/usr/local/bin/ops-agent-entrypoint"]
