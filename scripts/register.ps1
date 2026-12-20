param([ValidateSet("Task","PM2")][string]$Mode="Task")
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..").Path
Set-Location $root
$python = (Resolve-Path ".venv\Scripts\python.exe").Path
if (!(Test-Path ".env")) { throw "Configure .env first" }
if ($Mode -eq "PM2") {
    & pm2.cmd start $python --name jarvis-daemon --cwd $root --interpreter none --restart-delay 60000 -- -u -m debate.jarvis
    if ($LASTEXITCODE) { throw "pm2 start failed" }
    & pm2.cmd save
    if ($LASTEXITCODE) { throw "pm2 save failed" }
    $pm2 = (Get-Command pm2.cmd).Source
    $action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument ('/d /c ""' + $pm2 + '" resurrect"') -WorkingDirectory $root
} else {
    $action = New-ScheduledTaskAction -Execute $python -Argument "-u -m debate.jarvis" -WorkingDirectory $root
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName jarvis-daemon -Action $action -Trigger $trigger -Settings $settings -User $user -Force
if ($Mode -eq "Task") { Start-ScheduledTask -TaskName jarvis-daemon }
