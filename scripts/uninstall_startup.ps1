$ErrorActionPreference = "Stop"

$StartupDir = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDir "tg-agent-hub.lnk"

if (Test-Path $ShortcutPath) {
    Remove-Item $ShortcutPath -Force
    Write-Host "Đã gỡ shortcut khỏi Startup: $ShortcutPath"
} else {
    Write-Host "Không tìm thấy shortcut Startup."
}

$Existing = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*-m bot.main*" -and $_.Name -like "python*" }

if ($Existing) {
    foreach ($proc in $Existing) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Đã dừng tiến trình bot (PID: $($proc.ProcessId))."
    }
} else {
    Write-Host "Hiện không có tiến trình bot nào đang chạy ngầm."
}
