# Morning run: Gmail sync, discovery, apply queue. With -Evening: Gmail sync only.
param([switch]$Evening)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
New-Item -ItemType Directory -Force -Path (Join-Path $root "data") | Out-Null
$log = Join-Path $root "data\daily.log"
$mode = if ($Evening) { "evening" } else { "morning" }
"=== $(Get-Date -Format s) $mode ===" | Out-File -Append -Encoding utf8 $log
if ($Evening) { & $py -m jobtracker daily --evening *>> $log } else { & $py -m jobtracker daily *>> $log }
