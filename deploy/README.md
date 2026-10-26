# SQLite 版一条命令部署（systemd）

面向 Linux 服务器：一个 `ops-agent serve` 进程 + 一个 SQLite 文件，不依赖外部数据库、Redis 或 Node 常驻。

> 本脚本只适用于 Linux + systemd，不是应用本身的限制。应用是纯 Python + SQLite，macOS/Windows 可以直接用仓库根目录的 `install.sh` / `install.ps1` 安装 CLI 并创建 `admin`；要开机自启，macOS 用 launchd、Windows 用计划任务/NSSM，或统一用 Docker Compose（仓库目前还没内置 Dockerfile，需要的话可以补）。

## 0. 前置

- Linux + systemd
- Python >= 3.10，且带 `venv`（Ubuntu/Debian：`apt-get install -y python3 python3-venv`）
- 首次安装能访问 PyPI（要装 `fastapi` / `uvicorn` 等依赖）；离线环境需自备依赖 wheel
- 磁盘：默认 CPU 版 torch 装完 venv 约 **978M**，留 ≥1.5G 空闲；`--torch cuda` 的 PyPI 版要 **5.4G+**
- root 权限（脚本会建系统用户、写 `/etc/systemd/system`）

## 1. 构建 wheel

```bash
cd /path/to/ops-agent
uv build
# 产物：dist/ops_agent-0.1.0-py3-none-any.whl
```

如果 `web/` 前端工程存在，先跑 `./scripts/build_web.sh` 再 `uv build`；当前仓库没有 `web/`，`/` 会是占位页。

## 2. 一条命令安装

```bash
sudo ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
```

也可以省略 `--wheel`，脚本会自动找最新的 `dist/ops_agent-*.whl`：

```bash
sudo ./deploy/install.sh
```

默认行为：

- 系统用户：`opsagent`
- 安装目录：`/opt/ops-agent`（venv 在 `/opt/ops-agent/venv`）
- 数据目录：`/var/lib/ops-agent`（SQLite + `session-secret` + 撤销名单）
- 环境文件：`/etc/ops-agent/ops-agent.env`
- systemd：`ops-agent.service`
- 监听：`0.0.0.0:8000`，直接 HTTP，不做证书
- 首次建租户 `default` 和管理员 `admin`
- 自动执行 `init-db`、安装 audit_logs append-only 触发器
- 启动后做 `/opsapi/health` 健康检查

安装完访问：

```text
http://<服务器IP>:8000/opsapi/docs
```

当前没有前端登录页，先用 API 文档调 `POST /opsapi/auth/login`。命令行验证：

```bash
curl -i -c /tmp/ops-cookies.txt \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"你的密码"}' \
  http://127.0.0.1:8000/opsapi/auth/login

curl -b /tmp/ops-cookies.txt http://127.0.0.1:8000/opsapi/auth/me
```

## 3. 安装体积与 torch 后端

venv 的体积大头是 `torch`（sentence-transformers 的依赖）：

| 装法 | 体积（实测干净 venv） | 耗时 |
|---|---|---|
| CPU 版（**默认**，`--index-url https://download.pytorch.org/whl/cpu`） | **978 MB** | ~18 秒 |
| PyPI 版（`--torch cuda`，wheel 里自带 CUDA 运行时） | **5.4 GB** | ~1 分 14 秒 |

磁盘小的机器（20G 盘的测试机装完 `/data` 只剩 3.4G）就用默认值；有 GPU 才需要退出：

```bash
sudo OPS_AGENT_TORCH=cuda ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
# 指定 CUDA 版本：OPS_AGENT_TORCH=cu126 / cu121 / cu128；AMD：rocm6.3
# 内网镜像：OPS_AGENT_TORCH_INDEX=https://mirror.tld/pytorch/whl/cpu
```

`--torch` 的取值和上面的环境变量等价：`cpu`（默认）、`cuda` / `auto`、`cu126`、`rocm6.3`。
`xpu` 部署脚本不支持（pip 没有统一的 xpu wheel 索引），用 `--torch-index` 指自己的镜像，
或改用仓库根目录的 `install.sh`（uv 支持 `--torch-backend xpu`）。

脚本的等价实现：先 `pip install torch --index-url <后端索引> --extra-index-url https://pypi.org/simple`
把 torch 装进 venv，再装 ops-agent wheel——torch 已满足，pip 就不会再去 PyPI 拉那份
带 CUDA 运行时的大包。装完会打印 `venv 里的 torch：<版本>`；官方索引的包版本号带本地段
（`2.14.1+cpu`），是 PyPI 版（`2.14.1`）时会 WARN 提示。

另外脚本给 pip 加了 `--no-compile`：pip 装完会顺手编译全部 `.pyc`（约 240M），
而服务本来就是带 `PYTHONDONTWRITEBYTECODE=1` 跑的，那份 .pyc 只值一次冷启动，不值 240M。
uv 默认就不预编译，这也是上面 978M 那个数字的来源。

重复执行（升级）不会重下 torch；要换后端先删 venv 再重跑：

```bash
sudo rm -rf /opt/ops-agent/venv && sudo ./deploy/install.sh --wheel <新 wheel>
```

## 4. 非交互安装

交互式安装时，`create-user` 会提示输入两次密码。CI 里不要把密码写进命令行（会进 shell history / `ps`），用环境变量注入：

```bash
read -r -s -p 'admin password: ' OPS_AGENT_ADMIN_PASSWORD; echo
export OPS_AGENT_ADMIN_PASSWORD
sudo --preserve-env=OPS_AGENT_ADMIN_PASSWORD \
  ./deploy/install.sh --wheel dist/ops_agent-0.1.0-py3-none-any.whl
unset OPS_AGENT_ADMIN_PASSWORD
```

如果 CI 直接以 root 运行，`export` 后去掉 `sudo` 即可。旧版 sudo 不支持 `--preserve-env=NAME` 时可用 `sudo -E`。

## 5. 常用选项

```bash
sudo ./deploy/install.sh --help

--host 127.0.0.1      # 只监听本机，配合 Nginx/Caddy/SSH 隧道
--port 8787           # 换端口
--data-dir /data/ops-agent
--app-dir /opt/ops-agent
--user opsagent
--tenant-name acme
--admin-username ops
--force               # 同版本也强制重装 wheel
--no-start            # 只安装，不启动 systemd
--torch cpu           # 默认，venv 约 978M；--torch cuda 装 PyPI 版（约 5.4G）
--torch-index URL     # 自定义 torch wheel 索引（内网镜像）
```

## 6. 升级

```bash
# 开发机
uv build
scp deploy/install.sh dist/ops_agent-0.1.0-py3-none-any.whl root@your-server:/tmp/

# 服务器（没有仓库时直接用 /tmp/install.sh）
sudo bash /tmp/install.sh --wheel /tmp/ops_agent-0.1.0-py3-none-any.whl
```

重复执行会保留已有数据库、环境文件和管理员，只替换代码并重启服务。

`init-db` 只建缺失表，**不会迁移已有表结构**；改列需要单独写迁移。

## 7. 查看状态/日志

```bash
systemctl status ops-agent --no-pager
journalctl -u ops-agent -f
curl -fsS http://127.0.0.1:8000/opsapi/health
```

## 8. 备份

```bash
scp scripts/backup-db.sh root@your-server:/usr/local/bin/ops-agent-backup
sudo chmod 755 /usr/local/bin/ops-agent-backup

sudo install -d -m 750 -o opsagent -g opsagent /var/backups/ops-agent
sudo -u opsagent /usr/local/bin/ops-agent-backup \
  /var/lib/ops-agent/ops-agent.db /var/backups/ops-agent 14
```

cron 示例：

```cron
30 3 * * * opsagent /usr/local/bin/ops-agent-backup /var/lib/ops-agent/ops-agent.db /var/backups/ops-agent 14 >> /var/log/ops-agent-backup.log 2>&1
```

## 9. 卸载

```bash
sudo systemctl disable --now ops-agent
sudo rm -f /etc/systemd/system/ops-agent.service
sudo systemctl daemon-reload
```

数据默认保留在 `/var/lib/ops-agent`；确认不再需要后再手工删除。`opsagent` 用户和 `/opt/ops-agent` 也按需清理。

## 10. 注意

- 默认 HTTP 暴露 `8000`，登录凭据明文传输；公网使用请加防火墙限制，或把 `--host` 改成 `127.0.0.1` 后接 TLS 反向代理。
- 只跑一个进程；不要用 `uvicorn --workers` 或多 worker gunicorn。
- SQLite 库放本地盘，不要放 NFS/SMB。
- 应用本身没有登录限流；公网建议在代理层对 `/opsapi/auth/login` 限流。
- 当前仓库没有 `web/`，`/` 是占位页；真实页面需要补前端工程后重新构建 wheel。
