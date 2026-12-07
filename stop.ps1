# Ask Autarch to checkpoint and stop. The principal gets up to 15 minutes to update STATE.md.
param([string]$Reason = 'owner stop from laptop')
$root = $PSScriptRoot
"$Reason at $((Get-Date).ToUniversalTime().ToString('s'))Z" | Set-Content -Encoding utf8 "$root\STOP"
Write-Host 'STOP written. The runner will checkpoint and exit; .\start.ps1 -Clear restarts it.'
