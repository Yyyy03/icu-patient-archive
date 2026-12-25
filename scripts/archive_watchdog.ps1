#Requires -Version 5.1
# Restart only a stopped task. Never force-stop a live writer or clear a lock.
$ErrorActionPreference='Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$service='PatientArchive-Continuous'
if (Test-Path -LiteralPath 'output\deepseek_review\parallel\drain.flag') { exit 0 }
$task=Get-ScheduledTask -TaskPath '\' -TaskName $service
if ($task.State -ne 'Ready') { exit 0 }
if ($task.Actions.WorkingDirectory -ne $PWD.Path -or
    $task.Actions.Arguments -notmatch 'parallel_archive_service\.py' -or
    $task.Actions.Arguments -match '--daily-signal') { exit 2 }
$running=Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'"
if ($running | Where-Object { $_.CommandLine -match '(parallel_archive_service|run_deepseek_reviews|backfill_patient_archives_db)\.py' }) {exit 0}
if (!(Test-Path -LiteralPath 'output\deepseek_review\parallel\drain.flag')) {
    Start-ScheduledTask -TaskPath '\' -TaskName $service
}
