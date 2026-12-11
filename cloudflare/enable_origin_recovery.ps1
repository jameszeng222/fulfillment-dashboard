param([Parameter(Mandatory)][string]$TaskName)

$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName $TaskName -TaskPath '\'
$periodic = $task.Triggers | Where-Object {
    $_.Enabled -and $_.Repetition.Interval -eq 'PT1M' -and -not $_.Repetition.Duration
}
if ($periodic) {
    Write-Output 'The one-minute origin trigger is already configured.'
    exit 0
}

$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$trigger.Repetition.StopAtDurationEnd = $false
Set-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath -Trigger (@($task.Triggers) + $trigger) | Out-Null
Write-Output 'Added the one-minute origin trigger.'
