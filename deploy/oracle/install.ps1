# Oracle 服务器上的 Windows 公开安装入口。
#
# 只负责把 wheel 下载地址固定到本机 /ops-agent/download/，然后执行真正的 install.ps1。
$ErrorActionPreference = "Stop"

$BaseUrl = $env:OPS_AGENT_BASE_URL
if ([string]::IsNullOrWhiteSpace($BaseUrl)) {
    $BaseUrl = "https://wworacle.haren.app:8443/ops-agent/download"
}

$Version = $env:OPS_AGENT_VERSION
if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = "0.1.3"
}

$env:OPS_AGENT_BASE_URL = $BaseUrl
$env:OPS_AGENT_VERSION = $Version

$installer = Invoke-RestMethod -Uri "$BaseUrl/install.ps1" -TimeoutSec 30
Invoke-Expression ($installer -join "`n")
