# Restart the tray listener and stop the worker so both run the current code.
# Waits while a recording is in progress, so it never cuts one off.
# Usage: powershell -NoProfile -File scripts\restart-windows.ps1
$ErrorActionPreference = "Stop"
$repo = Split-Path $PSScriptRoot -Parent
$tmp = Join-Path $env:TEMP "speakeasy"
$pidFile = Join-Path $tmp "record.pid"
$log = Join-Path $tmp "timing.log"

$waited = 0
while (Test-Path $pidFile) {
    if ($waited -eq 0) { Write-Host "Recording in progress, waiting for it to finish..." }
    Start-Sleep -Seconds 2
    $waited += 2
    if ($waited -ge 900) { Write-Error "Still recording after 15 minutes, giving up." }
}

Push-Location $repo
try {
    $before = if (Test-Path $log) { (Get-Content $log).Count } else { 0 }
    & .\speakeasy.cmd --stop-listener | Out-Null
    Start-Process .\venv\Scripts\pythonw.exe -ArgumentList "-m", "speakeasy", "--listen" -WindowStyle Hidden
    $started = $false
    for ($i = 0; $i -lt 30 -and -not $started; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $log) {
            $started = [bool](Get-Content $log | Select-Object -Skip $before | Select-String "listener: started")
        }
    }
    if (-not $started) { Write-Error "Listener didn't log 'listener: started' within 15 s; see $tmp\listener.log." }
    & .\speakeasy.cmd --stop-worker | Out-Null
    Write-Host "Listener restarted and worker stopped (the next dictation starts a fresh one)."
} finally {
    Pop-Location
}
