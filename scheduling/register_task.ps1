# Registers the daily run with Windows Task Scheduler.
#
# The previous attempt at this (in the earlier tracker) produced 3 complete
# runs in 10 days. Two causes, both addressed here:
#
#   1. The machine was asleep at the trigger time  -> -WakeToRun
#   2. Runs were killed mid-flight when it slept   -> a power-request during
#      execution, plus a short execution limit so a hung run does not block
#      tomorrow's instead of silently occupying the slot.
#
#   Register: powershell -ExecutionPolicy Bypass -File scheduling\register_task.ps1
#   Inspect:  schtasks /Query /TN AISignalMonitor /V /FO LIST
#   Run now:  schtasks /Run /TN AISignalMonitor
#   Remove:   schtasks /Delete /TN AISignalMonitor /F

$ErrorActionPreference = "Stop"

$TaskName = "AISignalMonitor"
$ProjectDir = Split-Path -Parent $PSScriptRoot
$RunPy = Join-Path $ProjectDir "run.py"

$Python = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if (-not $Python) { $Python = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $Python) { throw "python not found on PATH" }
if (-not (Test-Path $RunPy)) { throw "run.py not found at $RunPy" }

Write-Host "Project: $ProjectDir"
Write-Host "Python:  $Python"

$Action = New-ScheduledTaskAction -Execute $Python `
    -Argument "`"$RunPy`"" -WorkingDirectory $ProjectDir

# 22:00 local time, after the US close.
$Trigger = New-ScheduledTaskTrigger -Daily -At 22:00

# MultipleInstances is StopExisting, not IgnoreNew. This matters more than it
# looks: with IgnoreNew, a single run that hangs -- for example because the
# machine slept mid-flight and suspended the process -- holds the slot forever
# and every following day is silently refused. StopExisting makes a stuck run
# self-healing: tomorrow's trigger kills it and starts clean.
$Settings = New-ScheduledTaskSettingsSet `
    -WakeToRun `
    -StartWhenAvailable `
    -DontStopIfGoingOnBatteries `
    -AllowStartIfOnBatteries `
    -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -MultipleInstances StopExisting `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Settings $Settings -Force `
    -Description "AI infrastructure signal monitor: daily collection, evaluation and email" | Out-Null

Write-Host ""
Write-Host "Registered '$TaskName' -- daily at 22:00 local time."
Write-Host "  WakeToRun          : wakes the machine from sleep for the run"
Write-Host "  StartWhenAvailable : a genuinely missed run fires on next wake"
Write-Host "  RestartCount 3     : a failed start is retried every 10 minutes"
Write-Host ""
Write-Host "Note: WakeToRun cannot wake a machine that is fully powered off or"
Write-Host "hibernated. If the PC is often off at night, use GitHub Actions"
Write-Host "instead -- see .github/workflows/daily.yml."
Write-Host ""
Write-Host "Test it now:  schtasks /Run /TN $TaskName"
