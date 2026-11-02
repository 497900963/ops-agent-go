# ops-agent 用户级安装器：Windows PowerShell。
#
# 用法：
#   irm https://.../install.ps1 | iex
#   $env:OPS_AGENT_VERSION="0.1.0"; irm https://.../install.ps1 | iex
#   $env:OPS_AGENT_ADMIN_PASSWORD="..."; irm https://.../install.ps1 | iex
#   $env:OPS_AGENT_TORCH="cuda"; irm https://.../install.ps1 | iex   # 默认 cpu
#
# 说明：
# - 只装 CLI（uv tool install），不注册 Windows 服务；开机自启可用计划任务/NSSM。
# - 页面（ops_agent/static）随 wheel 分发，运行期不需要 Node。
# - 默认装到 %USERPROFILE%\.local\bin，不要求管理员权限；数据默认在 %USERPROFILE%\.ops-agent。
# - 默认创建 admin 用户；不设 OPS_AGENT_ADMIN_PASSWORD 时用安全提示输入两次密码。
# - 默认装 CPU 版 torch（uv --torch-backend=cpu，环境约 978M）；GPU 机器设
#   $env:OPS_AGENT_TORCH="cuda" 才回 PyPI 版（带 CUDA 运行时，约 5.5G）。
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = $env:OPS_AGENT_REPO
if ([string]::IsNullOrWhiteSpace($Repo)) { $Repo = "497900963/ops-agent" }

$Version = $env:OPS_AGENT_VERSION
$BaseUrl = $env:OPS_AGENT_BASE_URL
$Wheel = $env:OPS_AGENT_WHEEL
# cpu（默认）= uv 的 CPU 后端；cuda = uv 的 auto（PyPI wheel，自带 CUDA 运行时）
$Torch = $env:OPS_AGENT_TORCH
$NoInit = $env:OPS_AGENT_NO_INIT -eq "1"
$NoAdmin = $env:OPS_AGENT_NO_ADMIN -eq "1"
$AdminUser = $env:OPS_AGENT_ADMIN_USER
if ([string]::IsNullOrWhiteSpace($AdminUser)) { $AdminUser = "admin" }
$AdminPassword = $env:OPS_AGENT_ADMIN_PASSWORD
$AdminTenantId = $env:OPS_AGENT_ADMIN_TENANT_ID
$TenantName = $env:OPS_AGENT_TENANT_NAME
if ([string]::IsNullOrWhiteSpace($TenantName)) { $TenantName = "默认客户" }
$AdminDone = $false
$InitOk = $false

# 密码只走 stdin，不留在环境里给后续子进程继承。
Remove-Item Env:\OPS_AGENT_ADMIN_PASSWORD -ErrorAction SilentlyContinue

function Info([string]$Message) { Write-Host "[ops-agent] $Message" -ForegroundColor Cyan }
function Warn([string]$Message) { Write-Warning "[ops-agent] $Message" }
function Fail([string]$Message) { throw "[ops-agent] $Message" }

function ConvertFrom-SecureStringPlain {
    param([System.Security.SecureString]$Secure)
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($Secure)
    try {
        return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

if (-not [string]::IsNullOrWhiteSpace($Version)) {
    $Version = $Version.TrimStart([char[]]"v")
}

# torch 后端解析（省约 4.5G）；其余值按 uv 的后端名原样透传，由 uv 自己校验。
$TorchBackend = "cpu"
if (-not [string]::IsNullOrWhiteSpace($Torch)) {
    $Torch = $Torch.Trim().ToLowerInvariant()
    if ($Torch -eq "cuda") {
        $TorchBackend = "auto"
    } elseif ($Torch -ne "cpu") {
        if ($Torch -match '^(auto|xpu|cu\d+|rocm[0-9.]+)$') {
            $TorchBackend = $Torch
        } else {
            Fail "OPS_AGENT_TORCH 只支持 cpu（默认）、cuda 或 uv 后端名（cu126 / rocm6.3 / xpu / auto）：$Torch"
        }
    }
}

$Tmp = Join-Path $env:TEMP ("ops-agent-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $Tmp -Force | Out-Null

try {
    if ([string]::IsNullOrWhiteSpace($Wheel)) {
        if ([string]::IsNullOrWhiteSpace($Version)) {
            if (-not [string]::IsNullOrWhiteSpace($BaseUrl)) {
                Fail "使用 OPS_AGENT_BASE_URL 时需要同时设置 OPS_AGENT_VERSION"
            }
            Info "解析最新 release..."
            try {
                $release = Invoke-RestMethod `
                    -Uri "https://api.github.com/repos/$Repo/releases/latest" `
                    -Headers @{ "User-Agent" = "ops-agent-installer" } `
                    -TimeoutSec 20
            } catch {
                Fail "无法读取 GitHub release；请先发布 tag（如 v0.1.0），或设置 `$env:OPS_AGENT_VERSION"
            }
            if ($null -eq $release -or [string]::IsNullOrWhiteSpace($release.tag_name)) {
                Fail "release 没有 tag_name；请设置 `$env:OPS_AGENT_VERSION"
            }
            $Version = $release.tag_name.TrimStart([char[]]"v")
        }

        if ([string]::IsNullOrWhiteSpace($BaseUrl)) {
            $BaseUrl = "https://github.com/$Repo/releases/download/v$Version"
        }
        $BaseUrl = $BaseUrl.TrimEnd([char[]]"/")
        $WheelName = "ops_agent-$Version-py3-none-any.whl"
        $WheelPath = Join-Path $Tmp $WheelName
        $SumsPath = Join-Path $Tmp "SHA256SUMS"

        Info "下载 $WheelName ..."
        try {
            Invoke-WebRequest -Uri "$BaseUrl/$WheelName" -OutFile $WheelPath -UseBasicParsing -TimeoutSec 120
            Invoke-WebRequest -Uri "$BaseUrl/SHA256SUMS" -OutFile $SumsPath -UseBasicParsing -TimeoutSec 30
        } catch {
            Fail "下载失败：${BaseUrl}；请检查版本/地址"
        }

        $pattern = "[ *]" + [regex]::Escape($WheelName) + "$"
        $line = Get-Content $SumsPath | Where-Object { $_ -match $pattern } | Select-Object -First 1
        if (-not $line) { Fail "SHA256SUMS 里没有 $WheelName" }

        $expected = (($line -split '\s+')[0]).ToLowerInvariant()
        $actual = (Get-FileHash -Algorithm SHA256 -Path $WheelPath).Hash.ToLowerInvariant()
        if ($actual -ne $expected) { Fail "wheel SHA256 校验失败" }
    } else {
        $WheelPath = (Resolve-Path $Wheel).Path
    }

    $WheelName = [System.IO.Path]::GetFileName($WheelPath)
    $Cache = $env:OPS_AGENT_CACHE
    if ([string]::IsNullOrWhiteSpace($Cache)) {
        $Cache = Join-Path $env:USERPROFILE ".cache\ops-agent"
    }
    New-Item -ItemType Directory -Path $Cache -Force | Out-Null
    $CachedWheel = Join-Path $Cache $WheelName
    if ($WheelPath -ne $CachedWheel) {
        Copy-Item -Path $WheelPath -Destination $CachedWheel -Force
    }
    $WheelPath = $CachedWheel

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Info "安装 uv..."
        $uvInstaller = Invoke-RestMethod -Uri "https://astral.sh/uv/install.ps1" -TimeoutSec 30
        Invoke-Expression ($uvInstaller -join "`n")
        $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Fail "uv 安装失败；请手动安装 https://docs.astral.sh/uv/"
    }

    # --torch-backend 是较新版本 uv 的开关；老版本 uv 没有它，退回旧行为（装 CUDA 版 torch）而不是直接失败。
    $TorchApplied = $false
    $InstallArgs = @("tool", "install", "--force")
    $UvHelp = (& uv tool install --help | Out-String)
    if ($UvHelp -match '--torch-backend') {
        $InstallArgs += @("--torch-backend", $TorchBackend)
        $TorchApplied = $true
    } else {
        Warn "当前 uv 版本不支持 --torch-backend，按旧行为安装（torch 会带 CUDA 运行时，约 5.5G）"
        Warn '升级 uv 后重跑可省到约 978M；显式确认旧行为可设 $env:OPS_AGENT_TORCH="cuda"'
    }

    if (-not $TorchApplied) {
        Info "安装 ops-agent（旧版 uv 没有 torch 后端开关，装的是 CUDA 版，环境约 5.5G）..."
    } elseif ($TorchBackend -eq "cpu") {
        Info "安装 ops-agent（CPU 版 torch，环境约 978M）..."
    } else {
        Info "安装 ops-agent（torch 后端 $TorchBackend，会带 CUDA 运行时，环境约 5.5G）..."
    }
    & uv @InstallArgs
    if ($LASTEXITCODE -ne 0) { Fail "uv tool install 失败" }
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"

    if (Get-Command ops-agent -ErrorAction SilentlyContinue) {
        & ops-agent --version
        if (-not $NoInit) {
            & ops-agent init-db
            if ($LASTEXITCODE -ne 0) { Fail "init-db 失败" }
            # 凭证加密密钥（age）：模型 API Key 与服务器凭证写库前都要用它加密。此前只有 README
            # 提到要手动生成，安装器没做，新装用户会在「添加模型」那一步撞 503「age 加密密钥不可用」。
            # 幂等：已存在时不覆盖、不报错（覆盖等于让库里已有凭证永久解不开），所以每次安装都跑。
            # 失败不阻断安装，但要当场喊出来——否则又会变成「装好了，一加模型就报错」。
            & ops-agent init-age-key
            if ($LASTEXITCODE -ne 0) {
                Warn "age 加密密钥生成失败；添加模型/凭证会报 503。请手动执行：ops-agent init-age-key"
            }
            $InitOk = $true
        }
    } else {
        Warn "ops-agent 不在 PATH；请把 $env:USERPROFILE\.local\bin 加入 PATH"
    }

    if ($InitOk -and -not $NoAdmin) {
        $ToolDir = & uv tool dir
        if ([string]::IsNullOrWhiteSpace($ToolDir)) {
            Warn "无法定位 uv tool 目录，跳过 admin 创建"
        } else {
            $ToolPy = Join-Path $ToolDir "ops-agent\Scripts\python.exe"
            if (-not (Test-Path $ToolPy)) {
                Warn "找不到安装环境的 Python：${ToolPy}；跳过 admin 创建"
            } else {
                $DbPath = & $ToolPy -c "from ops_agent.config import db_path; print(db_path())"
                if ([string]::IsNullOrWhiteSpace($DbPath)) {
                    Warn "无法解析数据库路径，跳过 admin 创建"
                } else {
                    $checkScript = 'import sqlite3,sys; con=sqlite3.connect(sys.argv[1]); row=con.execute("SELECT 1 FROM users WHERE username=?", (sys.argv[2],)).fetchone(); print("1" if row else "0"); con.close()'
                    $AdminExists = & $ToolPy -c $checkScript $DbPath $AdminUser
                    if ($AdminExists -eq "1") {
                        Info "管理员已存在，跳过：${AdminUser}（不会重置密码）"
                        $AdminDone = $true
                    } else {
                        # 没显式指定租户时先确保库里有租户可用（首装自动建默认租户），管理员直接绑上去；
                        # 显式给了 OPS_AGENT_ADMIN_TENANT_ID 就按给的来，不自动建。对齐 install.sh 的 ensure_tenant。
                        if ([string]::IsNullOrWhiteSpace($AdminTenantId)) {
                            $tenantScript = @'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
try:
    row = con.execute("SELECT id FROM tenants ORDER BY id LIMIT 1").fetchone()
    if row:
        print(row[0])
    else:
        cur = con.execute("INSERT INTO tenants (name, created_at) VALUES (?, datetime('now'))", (sys.argv[2],))
        con.commit()
        print(cur.lastrowid)
        print("created")
except sqlite3.Error:
    pass
finally:
    con.close()
'@
                            try {
                                $tenantOut = & $ToolPy -c $tenantScript $DbPath $TenantName
                                if ($tenantOut) {
                                    $AdminTenantId = ($tenantOut | Select-Object -First 1)
                                    if ($tenantOut -contains "created") {
                                        Info "已建默认租户：#${AdminTenantId} ${TenantName}"
                                    }
                                } else {
                                    Warn "无法确认租户，管理员将不绑租户创建（登录后需先建租户再绑定）"
                                }
                            } catch {
                                Warn "无法确认租户，管理员将不绑租户创建（登录后需先建租户再绑定）"
                            }
                        }
                        $createArgs = @("-m", "ops_agent.cli", "create-user", "--username", $AdminUser, "--db", $DbPath, "--password-stdin")
                        if (-not [string]::IsNullOrWhiteSpace($AdminTenantId)) {
                            $createArgs += @("--tenant-id", $AdminTenantId)
                        }
                        if (-not [string]::IsNullOrEmpty($AdminPassword)) {
                            Info "创建管理员：$AdminUser"
                            $AdminPassword | & $ToolPy @createArgs
                            if ($LASTEXITCODE -eq 0) { $AdminDone = $true } else { Warn "管理员创建失败；请手动执行 create-user" }
                            $AdminPassword = $null
                        } else {
                            try {
                                $secure1 = Read-Host "设置 $AdminUser 密码" -AsSecureString
                                $secure2 = Read-Host "再输一次" -AsSecureString
                                $plain1 = ConvertFrom-SecureStringPlain $secure1
                                $plain2 = ConvertFrom-SecureStringPlain $secure2
                                if ([string]::IsNullOrEmpty($plain1)) {
                                    Warn "密码为空，跳过 admin 创建"
                                } elseif ($plain1 -cne $plain2) {
                                    Warn "两次密码不一致，跳过 admin 创建"
                                } else {
                                    Info "创建管理员：$AdminUser"
                                    $plain1 | & $ToolPy @createArgs
                                    if ($LASTEXITCODE -eq 0) { $AdminDone = $true } else { Warn "管理员创建失败；请手动执行 create-user" }
                                }
                                $plain1 = $null
                                $plain2 = $null
                            } catch {
                                Warn "无法交互输入密码；请设置 OPS_AGENT_ADMIN_PASSWORD 或手动执行 create-user"
                            }
                        }
                    }
                }
            }
        }
    }

    Write-Host ""
    Write-Host "安装完成。"
    Write-Host "然后打开 http://127.0.0.1:8000"
    if ($AdminDone) {
        Write-Host "管理员：$AdminUser 已就绪（已有账号不会重置密码）"
        Write-Host "下一步："
        Write-Host "  ops-agent serve"
    } else {
        $AdminCmd = "ops-agent create-user --username $AdminUser"
        if (-not [string]::IsNullOrWhiteSpace($AdminTenantId)) {
            $AdminCmd += " --tenant-id $AdminTenantId"
        }
        Write-Host "下一步："
        Write-Host "  $AdminCmd"
        Write-Host "  ops-agent serve"
    }

    if (-not $TorchApplied) {
        Write-Host "当前 uv 不支持 torch 后端开关，装的是 CUDA 版（约 5.5G）；升级 uv 后重跑可省到约 978M"
    } elseif ($TorchBackend -eq "cpu") {
        Write-Host 'torch 后端：cpu（环境约 978M）。GPU 机器装 CUDA 版：$env:OPS_AGENT_TORCH="cuda" 后重跑（约 5.5G）'
    } else {
        Write-Host "torch 后端：$TorchBackend（环境约 5.5G，已带 CUDA 运行时）"
    }
} finally {
    if (Test-Path $Tmp) {
        Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
    }
}
