# Runs the LMIS pipelines one after another, for Windows Task Scheduler.
# Registered by scripts\register_schedule.ps1 (5th, 15th and 25th of each
# month). Can also be run by hand from PowerShell:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_scheduled.ps1
#
# Each pipeline runs once - there are NO retries here. Each pipeline already
# handles its own retries, and server-not-available errors must never be
# retried. A failed pipeline is logged and the next one still runs. The
# script exits 1 if any pipeline failed, so Task Scheduler's "Last Run
# Result" shows it.

$ErrorActionPreference = "Continue"

# Project root = the folder above this scripts\ folder. .env is loaded from
# here automatically by the pipelines.
$ProjectDir = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectDir

# The jobs and their order are in run_all.yaml in the project folder, the
# same list `uv run python -m lmis_pipeline.run_all` uses by hand.

# Logs: one file per scheduled run, kept for 180 days.
$LogDir = Join-Path $ProjectDir "run_data\scheduled_logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$Log = Join-Path $LogDir "scheduled_$Stamp.log"
Get-ChildItem $LogDir -Filter "scheduled_*.log" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-180) } |
    Remove-Item -ErrorAction SilentlyContinue

function Write-Log([string]$Message) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

# Task Scheduler doesn't always see the same PATH as your terminal, so look
# for uv in the usual install locations too.
$Uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $Uv) {
    foreach ($candidate in @(
        "$env:USERPROFILE\.local\bin\uv.exe",
        "$env:USERPROFILE\.cargo\bin\uv.exe",
        "$env:LOCALAPPDATA\Programs\uv\uv.exe"
    )) {
        if (Test-Path $candidate) { $Uv = $candidate; break }
    }
}
if (-not $Uv) {
    Write-Log "ERROR: uv not found on PATH or in the usual install folders - nothing was run."
    exit 1
}

# Portuguese product/place names would otherwise hit the Windows console
# code page when output is written to the log file.
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

Write-Log "Scheduled run started in $ProjectDir (uv: $Uv)"
# cmd /c so the output goes straight into the log file, without PowerShell
# 5.1 turning stderr lines into error records
cmd /c "`"$Uv`" run python -m lmis_pipeline.run_all >> `"$Log`" 2>&1"
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Log "Scheduled run finished with failures (exit code $code), see the summary above"
    exit 1
}
Write-Log "Scheduled run finished - all pipelines OK"
exit 0
