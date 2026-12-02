# Runs LinkedIn discovery + Gmail sync once. Task Scheduler calls this every morning.
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
New-Item -ItemType Directory -Force -Path (Join-Path $root "data") | Out-Null
$log = Join-Path $root "data\daily.log"
"=== $(Get-Date -Format s) ===" | Out-File -Append -Encoding utf8 $log
& $py -m jobtracker daily *>> $log
