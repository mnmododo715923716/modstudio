# Stop Mod Studio on Windows: the host supervisor, then the web container. Task containers that are still
# running keep running and are re-adopted when scripts\start.ps1 starts the supervisor again.
#   powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
Set-Location (Split-Path $PSScriptRoot -Parent)
$old = Get-Content run\supervisor.pid -ErrorAction SilentlyContinue
$proc = if ($old) { Get-CimInstance Win32_Process -Filter "ProcessId=$old" -ErrorAction SilentlyContinue } else { $null }
if ($proc -and $proc.CommandLine -match 'runner_supervisor') { Stop-Process -Id $old -Force; Write-Host "调度器已停止（pid $old）" }
else { Write-Host "调度器未在运行" }
docker compose stop web llmproxy
