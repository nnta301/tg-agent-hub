param(
    [int]$WaitPid = 0
)

$ErrorActionPreference = "Stop"

$StartScript = Join-Path $PSScriptRoot "start_bot.ps1"

if ($WaitPid -gt 0) {
    for ($i = 0; $i -lt 16; $i++) {
        if (-not (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 500
    }
}

$Existing = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*-m bot.main*" -and $_.Name -like "python*" }

if ($Existing) {
    foreach ($proc in $Existing) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Đã dừng tiến trình bot cũ (PID: $($proc.ProcessId))."
    }
    Start-Sleep -Seconds 1
}

& $StartScript
