# Restartable workers and intervention alerts

Use one trusted OSS Sweep installation and a private, local state directory per PC. Keep the scheduler's working directory separate from repositories under review. Set a weekly allocation for each PC so their sum fits your total allowance. Each PC has its own ledger. Keep SQLite files on local storage.

## Check one pass

Start in the trusted worker directory where you initialized `oss-sweep.toml` and queued tasks. Use Python 3.13 or newer. Install the same OSS Sweep version on each PC.

```sh
python -m oss_sweep doctor
python -m oss_sweep worker --dry-run --max-jobs 5
python -m oss_sweep supervise --max-jobs 1
python -m oss_sweep alerts
```

The third command can spend model credit. The default `supervise` pass claims up to five jobs and stops dispatching after 300 seconds. An active provider call may finish later. Empty queues and deferred jobs return immediately. An OS scheduler can invoke the command every five minutes without keeping an idle Python process in memory.

Use one dispatch method per state directory. The supervisor holds a separate SQLite writer lock for the duration of a pass. A concurrent supervisor exits with `supervisor_busy`. Interactive `worker` and `review` commands share the budget ledger and keep their original dispatch behavior. They do not check the supervisor's cooldown.

## Handle exceptions

| Event | Automatic behavior | Operator action |
| --- | --- | --- |
| Weekly allowance spent | The supervisor saves the blocked task and waits for Monday at 00:00 UTC. It checks the ledger again before inference. | Use `supervise --resume` to recheck a deliberately changed allowance earlier. |
| Request exceeds the entire cap or unresolved reservations consume the allowance | The supervisor records an alert, leaves the task blocked and continues with other work. | Inspect `budget` and `queue show TASK_ID`. After resolving the cause, use `queue retry TASK_ID` for a confirmed pre-inference block. |
| Provider returns HTTP 429 | The supervisor pauses the queue. It retries after at least 15 minutes, then at least one hour. Longer valid `Retry-After` values take precedence. Each retry has a separate attempt ID, report and budget reservation. | Wait for the scheduled pass. After a third refusal or a delay over 31 days, check the provider and resume manually. |
| Other provider failure, such as a timeout | The failed job stays out of the queue. The supervisor pauses further dispatch and adds an alert. | Inspect the report and charges. After fixing the provider, run `python -m oss_sweep supervise --resume` to continue with other jobs. |
| PC or process stops during a claim | The next supervisor marks its abandoned claim `needs_review`, keeps its reservation and continues with other queued work. | Check the existing report and provider usage before considering any new inference. |
| Provider or model changes during a wait | The task stays blocked and an alert identifies the change. | Restore the original settings or cancel the blocked task. |
| Missing local model or invalid setup | The supervisor leaves queued jobs untouched and records a setup alert. | Run `doctor` under the scheduler account and correct its environment. |

OSS Sweep charges the full reservation when the provider does not report usage, including HTTP 429 failures. Pending reservations survive a reboot and a weekly reset. A local spending cap cannot determine a model subscription's remaining quota. External host-agent sessions have their own accounting.

After an abrupt shutdown, run `python -m oss_sweep --json budget` and inspect `outstanding_reservations`. Match each job key to `queue show TASK_ID`, the saved report and the provider's usage records. Keep an unresolved reservation charged. Once the worker has stopped and you have reconciled the attempt, an operator can call `BudgetLedger.settle(reservation_id, tokens, microusd)` for verified usage or `BudgetLedger.fail_closed(reservation_id)` for the full estimate. Both methods record the charge against the original week. The CLI has no manual settlement command. Preserve the ledger and the result directory with the review record.

Use `python -m oss_sweep alerts` for current interventions and `python -m oss_sweep alerts --all` for history. Add `--desktop` to `supervise` for local popups. Run `python -m oss_sweep monitor --desktop --inbox PR-Inbox.html` on one signed-in operator PC to check authored GitHub pull requests and save a searchable local report. The [monitor](ALERTS.md) needs an authenticated `gh` CLI. Each machine keeps its own alert inbox. Graphical notifications require a desktop session.

## Windows Task Scheduler

Run this PowerShell example from the trusted worker directory with its Python installation selected. It registers a repeating task for the current interactive user. After a reboot, the worker starts at sign-in. The second trigger repeats every five minutes. [Microsoft documents these task triggers](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasktrigger) and [task registration](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/register-scheduledtask).

```powershell
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$pythonw = Join-Path (Split-Path (Get-Command python.exe).Source) 'pythonw.exe'
if (!(Test-Path -LiteralPath $pythonw)) { throw 'Select a Python installation with pythonw.exe.' }
$login = New-ScheduledTaskTrigger -AtLogOn -User $identity
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
$action = New-ScheduledTaskAction -Execute $pythonw -Argument '-m oss_sweep supervise --desktop' -WorkingDirectory (Get-Location).Path
Register-ScheduledTask -TaskName 'OSS Sweep worker' -Action $action -Trigger @($login, $repeat) -Settings $settings -Principal $principal
Get-ScheduledTaskInfo -TaskName 'OSS Sweep worker'
```

For a dedicated headless PC, use Task Scheduler to select a restricted worker account, an **At startup** trigger that repeats indefinitely, and **Run whether user is logged on or not**. Omit `--desktop`. Verify that the account can read its configuration, write its state and reach the provider. Keep credentials out of task arguments.

Use the [Windows monitor installer](ALERTS.md) on the operator PC for a separate read-only monitoring task. To pause the worker, run `Disable-ScheduledTask -TaskName 'OSS Sweep worker'`. Let any current request finish.

## Linux systemd user timer

These example files assume a trusted directory at `~/oss-worker` with a virtual environment at `.venv`. Install OSS Sweep in that environment and run the checks above from this directory. Save both files in `~/.config/systemd/user/`.

`oss-sweep.service`

```ini
[Unit]
Description=Process a bounded OSS Sweep batch

[Service]
Type=oneshot
WorkingDirectory=%h/oss-worker
ExecStart=%h/oss-worker/.venv/bin/python -m oss_sweep supervise
```

`oss-sweep.timer`

```ini
[Unit]
Description=Check OSS Sweep after startup and between batches

[Timer]
OnStartupSec=2min
OnUnitInactiveSec=5min
RandomizedDelaySec=45s

[Install]
WantedBy=timers.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now oss-sweep.timer
systemctl --user list-timers oss-sweep.timer
journalctl --user -u oss-sweep.service -n 30
```

The [systemd timer](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html) staggers requests across PCs. For unattended startup before login, an administrator can enable [lingering](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html) for the dedicated worker account with `loginctl enable-linger WORKER_ACCOUNT`. A service may have a different environment from an interactive shell. Check provider access under the actual service account.

For desktop monitoring, create a second user service and timer with a different basename, use `monitor --desktop --inbox PR-Inbox.html` in `ExecStart` and set `OnUnitInactiveSec=2h`. Linux popups need `notify-send` and access to the desktop session. To stop future worker passes, run `systemctl --user disable --now oss-sweep.timer`. Let the current service finish before moving its state.
