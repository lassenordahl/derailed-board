# Registers the scheduled task that keeps the look board current: sync.py every 5 minutes while Lasse is logged on.
# Re-run to update it. Remove with: Unregister-ScheduledTask -TaskName "Derailed look board sync" -Confirm:$false
$ErrorActionPreference = "Stop"
$name = "Derailed look board sync"
$python = (& py -3 -c "import sys; print(sys.executable)").Trim()
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
$script = Join-Path $PSScriptRoot "sync.py"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Collects Derailed standard shots from Downloads\Derailed-board and publishes lassenordahl.com/board. Log: %LOCALAPPDATA%\derailed-board\sync.log" -Force | Out-Null
Write-Output "Registered '$name': $pythonw $script every 5 minutes."
