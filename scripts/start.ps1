# Mod Studio on Windows (supervisor on Windows Python, as on this machine): start Docker Desktop if needed,
# the web container, then the host supervisor. Safe to run again: running parts are left alone.
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1 [-Db folder|volume]
# -Db: where the database lives this run. folder (default) = <数据目录>\db, visible in Windows; volume = the
# Docker volume (much faster on Docker Desktop), copied back to <数据目录>\db\volume-backups after every 4 small
# tasks or 1 big one. Switching either way moves the newest data. Without -Db an interactive run asks.
param([ValidateSet("folder", "volume", "")][string]$Db = "")
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not (Test-Path .env)) { throw ".env 不存在：先按 README 生成配置" }
$port = ((Get-Content .env | Where-Object { $_ -match '^MODSTUDIO_PORT=' }) -replace '^MODSTUDIO_PORT=', '') -as [int]
if (-not $port) { $port = 8000 }

docker info *> $null
if ($LASTEXITCODE -ne 0) {
    $exe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    if (-not (Test-Path $exe)) { throw "Docker 未运行，且找不到 $exe" }
    Write-Host "启动 Docker Desktop…"
    Start-Process $exe
    for ($i = 0; $i -lt 60; $i++) { Start-Sleep 5; docker info *> $null; if ($LASTEXITCODE -eq 0) { break } }
    if ($LASTEXITCODE -ne 0) { throw "Docker Desktop 5 分钟内未就绪" }
}
Write-Host "Docker 已就绪"

if (-not $Db) {
    $Db = "folder"
    if ([Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
        $ans = Read-Host "数据库放在哪里？[1] Windows 数据文件夹（默认，直接回车）  [2] Docker 卷（更快，定期备份到数据文件夹）"
        if ($ans.Trim() -in @("2", "volume")) { $Db = "volume" }
    }
}
$env:MODSTUDIO_DB_DIR = if ($Db -eq "volume") { "/db" } else { "" }
Write-Host ("数据库位置：" + $(if ($Db -eq "volume") { "Docker 卷（每 4 次微调或 1 次大调备份到数据文件夹\db\volume-backups）" } else { "Windows 数据文件夹" }))

# Credential proxy key (security audit finding 6): generated once, kept in .env.
if (-not (Select-String -Path .env -Pattern '^MODSTUDIO_PROXY_KEY=.{32,}' -Quiet)) {
    $bytes = New-Object byte[] 36; [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $key = [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
    Add-Content -Path .env -Value "MODSTUDIO_PROXY_KEY=$key" -Encoding UTF8
    Write-Host "已生成 MODSTUDIO_PROXY_KEY（模型凭据代理密钥）"
}
$net = ((Get-Content .env | Where-Object { $_ -match '^MODSTUDIO_TASK_NETWORK=' }) -replace '^MODSTUDIO_TASK_NETWORK=', '')
if (-not $net) { $net = "modstudio-tasks" }
docker network inspect $net *> $null
if ($LASTEXITCODE -ne 0) { docker network create $net | Out-Null }

# A changed location recreates the container; its start (cli migrate) moves the database over.
docker compose up -d web llmproxy
for ($i = 0; $i -lt 60; $i++) {
    try { Invoke-WebRequest "http://127.0.0.1:$port/api/health" -UseBasicParsing -TimeoutSec 3 | Out-Null; $ok = $true; break } catch { Start-Sleep 1 }
}
if (-not $ok) { throw "网页 60 秒内未就绪，查看：docker compose logs web" }
Write-Host "网页已就绪"

New-Item -ItemType Directory -Force run | Out-Null
$old = Get-Content run\supervisor.pid -ErrorAction SilentlyContinue
$proc = if ($old) { Get-CimInstance Win32_Process -Filter "ProcessId=$old" -ErrorAction SilentlyContinue } else { $null }
if ($proc -and $proc.CommandLine -match 'runner_supervisor') {
    Write-Host "调度器已在运行（pid $old）"
} else {
    # Created through WMI, the supervisor is not a child of this shell: it inherits no handles (a caller that pipes
    # this script's output does not hang) and is not killed when the window or job that ran the script goes away.
    $py = (Get-Command python).Source
    $cwd = (Get-Location).Path
    $cmd = "cmd.exe /c `"`"$py`" supervisor\runner_supervisor.py --env-file .env >> run\supervisor.log 2>> run\supervisor.err.log`""
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = $cwd }
    if ($r.ReturnValue -ne 0) { throw "调度器启动失败（Win32_Process.Create 返回 $($r.ReturnValue)）" }
    $sup = $null
    for ($i = 0; $i -lt 20 -and -not $sup; $i++) {
        Start-Sleep -Milliseconds 500
        $sup = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($r.ProcessId) AND Name='python.exe'" -ErrorAction SilentlyContinue
    }
    if (-not $sup) { Get-Content run\supervisor.err.log -Tail 20 -ErrorAction SilentlyContinue; throw "调度器启动失败" }
    $sup.ProcessId | Set-Content run\supervisor.pid
    Start-Sleep 3
    if (-not (Get-Process -Id $sup.ProcessId -ErrorAction SilentlyContinue)) { Get-Content run\supervisor.err.log -Tail 20; throw "调度器启动后退出" }
    Write-Host "调度器已启动（pid $($sup.ProcessId)），日志 run\supervisor.log"
}
Write-Host "Mod Studio: http://127.0.0.1:$port/"
