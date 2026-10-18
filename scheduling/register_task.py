#!/usr/bin/env python
"""Register the daily task, via XML.

Why not the PowerShell cmdlet: `New-ScheduledTaskSettingsSet` only exposes
Parallel, Queue and IgnoreNew for -MultipleInstances. The value this task needs
is StopExisting, which Task Scheduler supports but that cmdlet cannot express.

StopExisting is the important setting here. With IgnoreNew, one run that hangs
-- for instance because the machine slept mid-flight and suspended the process
-- holds the "already running" slot indefinitely, and every following day is
silently refused. That is exactly how two consecutive daily runs were lost.
StopExisting makes it self-healing: tomorrow's trigger kills yesterday's ghost
and starts clean.

    python scheduling/register_task.py            register or replace
    python scheduling/register_task.py --remove   delete it
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TASK_NAME = "AISignalMonitor"
PROJECT = Path(__file__).resolve().parent.parent

XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>AI infrastructure signal monitor: daily collection, evaluation and notification</Description>
    <URI>\\{name}</URI>
  </RegistrationInfo>
  <Triggers>
    <!-- Three triggers, because one fixed time has now failed three times.
         The machine is simply not reliably awake at 22:00, and a missed
         trigger costs that day's data permanently: no free source here offers
         backfill.

         Extra runs are free. A same-day rerun writes zero new rows (raw rows
         are keyed on source+metric+timestamp and ignored on conflict), and a
         full cycle takes about a minute; a run within
         collect.min_interval_minutes of the last one exits at once, and a run
         that finds another one live stands down (monitor/guard.py). -->

    <!-- 1. The intended time, after the US close. -->
    <CalendarTrigger>
      <StartBoundary>2026-01-01T22:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>

    <!-- 2. Every four hours while the machine is on, so any waking hour
            catches the day. -->
    <CalendarTrigger>
      <StartBoundary>2026-01-01T07:00:00</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT4H</Interval>
        <Duration>P1D</Duration>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>

    <!-- 3. Shortly after logon, so switching the machine on is enough. -->
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Delay>PT3M</Delay>
      <UserId>{user}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>StopExisting</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>true</WakeToRun>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT10M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{python}</Command>
      <Arguments>"{script}"</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def find_python() -> str:
    # pythonw keeps a console window from flashing at 22:00. run.py already
    # handles the absence of stdout that this implies.
    for name in ("pythonw.exe", "python.exe"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("python not found on PATH")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser()
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()

    if args.remove:
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
        print(f"removed {TASK_NAME}")
        return 0

    python = find_python()
    script = PROJECT / "run.py"
    if not script.exists():
        raise SystemExit(f"run.py not found at {script}")

    import getpass, os

    domain = os.environ.get('USERDOMAIN') or os.environ.get('COMPUTERNAME') or ''
    account = getpass.getuser()
    user = f"{domain}" + "\\" + account if domain else account
    xml = XML.format(name=TASK_NAME, python=python, script=script,
                     workdir=PROJECT, user=user)

    # schtasks /XML expects UTF-16; the project path contains Hebrew, so the
    # encoding has to be explicit rather than left to the console codepage.
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False,
                                     encoding="utf-16") as handle:
        handle.write(xml)
        xml_path = handle.name

    try:
        result = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print((result.stdout or "") + (result.stderr or ""))
            return result.returncode
    finally:
        Path(xml_path).unlink(missing_ok=True)

    print(f"registered {TASK_NAME}")
    print(f"  python  : {python}")
    print(f"  script  : {script}")
    print(f"  account : {user}")
    print()
    print("  triggers: daily 22:00, every 4 hours, and 3 minutes after logon")
    print("  a same-day rerun is a no-op, so extra runs cost nothing")
    print("  MultipleInstancesPolicy=StopExisting -- a stuck run no longer")
    print("  blocks the following days")
    print()
    print(f"  test now : schtasks /Run /TN {TASK_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
