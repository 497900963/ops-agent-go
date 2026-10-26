# Oracle 服务器部署

当前服务器：`oracle`（`ubuntu@161.153.102.171`，Ubuntu 24.04 aarch64）。

## 访问地址

- 页面：`https://wworacle.ccwu.cc:8443/ops-agent/`
- API 文档：`https://wworacle.ccwu.cc:8443/opsapi/docs`
- Unix 安装器：`https://wworacle.ccwu.cc:8443/ops-agent/install.sh`
- Windows 安装器：`https://wworacle.ccwu.cc:8443/ops-agent/install.ps1`

## 组成

- systemd 服务：`ops-agent`，只监听 `127.0.0.1:8000`
- 数据目录：`/var/lib/ops-agent`
- 环境文件：`/etc/ops-agent/ops-agent.env`（`OPS_AGENT_COOKIE_SECURE=1`）
- 静态安装包：`/var/www/ops-agent/download/`
- 公开入口：`/var/www/ops-agent/install.sh`、`install.ps1`
- Nginx：复用现有 8443 server（证书 `wworacle.ccwu.cc`），不碰 443 上的 Xray
- 80 端口只把 `/ops-agent/` 跳到 8443

## 更新

```bash
# 本地构建
uv build

# 上传 wheel 和 SHA256SUMS 到服务器
scp dist/ops_agent-0.1.0-py3-none-any.whl dist/SHA256SUMS oracle:/tmp/

# 服务器上替换静态包并升级服务
ssh oracle
sudo cp /tmp/ops_agent-0.1.0-py3-none-any.whl /var/www/ops-agent/download/
sudo cp /tmp/SHA256SUMS /var/www/ops-agent/download/
sudo bash /tmp/ops-agent-stage/deploy/install.sh \
  --wheel /var/www/ops-agent/download/ops_agent-0.1.0-py3-none-any.whl \
  --host 127.0.0.1 --port 8000
```

升级时 `deploy/install.sh` 会保留已有数据库和管理员，不会重置密码。

## 管理员密码

首次部署时生成随机密码并写入服务器 root-only 文件：

```bash
ssh oracle 'sudo cat /root/ops-agent-admin-password'
```

登录后请尽快更换；当前 CLI 没有改密命令时，可再建一个管理员并停用旧账号（或在数据库中更新密码哈希）。

## Nginx 修改点

`/etc/nginx/sites-available/relay` 的 80 和 8443 server 块各插入一行 include：

```nginx
include /etc/nginx/snippets/ops-agent-http.conf;
include /etc/nginx/snippets/ops-agent.conf;
```

实际 include 文件来自本目录的 `nginx-ops-agent-http.conf` / `nginx-ops-agent.conf`。
