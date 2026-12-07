# Start the Autarch runner detached (survives closing this terminal).
#   .\start.ps1            start (refuses if STOP exists)
#   .\start.ps1 -Clear     remove STOP first, then start
param([switch]$Clear)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$py = (Get-Command python -ErrorAction Stop).Source   # the python on PATH
if ($Clear -and (Test-Path "$root\STOP")) {
    Remove-Item "$root\STOP"
    Write-Host 'STOP removed.'
}
if (Test-Path "$root\STOP") {
    Write-Host "STOP is present: $(Get-Content "$root\STOP" -Raw)"
    Write-Host 'Run .\start.ps1 -Clear to remove it and start.'
    exit 1
}
$lock = "$root\autarch\state\run.lock"
if (Test-Path $lock) {
    $held = Get-Content $lock -Raw | ConvertFrom-Json
    # A PID alone proves nothing: Windows reuses them. Only a live process running run.py counts.
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($held.pid)" -ErrorAction SilentlyContinue
    if ($proc -and $proc.CommandLine -match 'run\.py') {
        Write-Host "Autarch is already running (pid $($held.pid))."
        exit 0
    }
}
New-Item -ItemType Directory -Force "$root\autarch\state" | Out-Null
$p = Start-Process -FilePath $py -ArgumentList @('-u', "$root\autarch\run.py") -WorkingDirectory $root `
    -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput "$root\autarch\state\runner.out.log" -RedirectStandardError "$root\autarch\state\runner.err.log"
Write-Host "Autarch runner started (pid $($p.Id)). Watch: Get-Content $root\autarch\state\run.log -Wait"
