$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $PythonW)) {
    Write-Error "Không tìm thấy pythonw.exe tại: $PythonW"
    exit 1
}

$Existing = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*-m bot.main*" -and $_.Name -like "python*" }

if ($Existing) {
    Write-Host "tg-agent-hub đang chạy ngầm (PID: $($Existing.ProcessId -join ', '))."
    exit 0
}

Start-Process -FilePath $PythonW `
    -ArgumentList "-m", "bot.main" `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden

Write-Host "Đã khởi chạy tg-agent-hub chạy ngầm. Xem log tại: $(Join-Path $RepoRoot 'logs\bot.log')"
