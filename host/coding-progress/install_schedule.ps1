param([Parameter(Mandatory=$true)][string]$Python)
$ErrorActionPreference = 'Stop'
$base = Join-Path $env:LOCALAPPDATA 'AgentWorkBench\coding-progress'
$worker = Join-Path $base 'bridge.py'
$pythonw = Join-Path (Split-Path -Parent $Python) 'pythonw.exe'
if (!(Test-Path -LiteralPath $worker) -or !(Test-Path -LiteralPath $pythonw)) { throw 'Install the collector first.' }
$taskName = 'AgentWorkBench-CodingProgress'
$arguments = '-X utf8 "' + $worker + '"'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions[0].Execute -ne $pythonw -or $existing.Actions[0].Arguments -ne $arguments) {
        throw 'Another scheduled task already uses this name.'
    }
} else {
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $base
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 3)
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $options = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $options | Out-Null
}
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName,State,@{n='Interval';e={$_.Triggers[0].Repetition.Interval}},@{n='RunLevel';e={$_.Principal.RunLevel}}
