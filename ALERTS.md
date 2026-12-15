# Intervention alerts

The monitor uses the active GitHub CLI account on github.com. It reads open pull requests authored by that account, including pull requests in forks and other owners' repositories. Run `gh auth status --hostname github.com` to check the account.

```console
python -m oss_sweep monitor --desktop --inbox PR-Inbox.html
python -m oss_sweep alerts
python -m oss_sweep alerts --all
```

The local inbox receives new alerts by default. Add `--desktop` to display one popup with a summary of new pull request alerts. Windows uses a native popup in your signed in desktop session. Linux uses `notify-send` in a desktop session. Run a scheduled command as the signed in desktop user and give it the same `--state-dir` as the inbox command. Delivery failures leave the alerts in the inbox. The inbox includes links to the relevant pull request or checks page.

The monitor reports requested changes, merge conflicts, failed checks on the current head commit, and recent unanswered comments from repository owners, members, or collaborators. A maintainer comment may need inspection to determine whether it asks for a change. The monitor considers top level discussion and submitted comment reviews from the last 14 days. Your later reply clears the discussion alert. Alerts apply to ready-for-review pull requests by default. Pass `--include-drafts` to check drafts for the same conditions. While a pull request is a draft, a draft-inclusive scan re-evaluates its alerts. Pending checks, ordinary requests for review, bot comments, and unresolved mergeability computations produce no new alerts. GitHub may continue to report a check rollup as pending while individual checks complete.

The monitor requests up to 50 PRs per page and 10 pages per run by default. A GitHub 502 or 504 response halves the page size at the saved cursor, down to 12. The monitor stops on authentication or quota errors. Use `--max-pages 200` for a large inventory. The time limit reaches 20 minutes at 100 pages. The monitor starts with the most recently created pull requests in each cycle and saves its position after every page. Repeating a run with the same mode continues from the saved position. Switching `--include-drafts` on or off starts a new cycle. New or changed conditions can take up to a full cycle to surface. An empty or quiet run produces no popup.

`checked` reports how many pull requests the current run read. `cycle_checked` includes earlier batches in the current cycle. `complete` indicates that GitHub returned the final page. `status` reports `partial` when a request or delivery failed or GitHub returned incomplete data. Two consecutive runs that fail to read any pull requests produce one monitor health alert. A subsequent successful read clears it. A rejected pagination cursor starts a new cycle on the next run. The monitor preserves active alerts for unseen pull requests while a cycle is in progress. It resolves alerts for absent pull requests once it reaches the end of the inventory.

An active condition produces one alert until it clears or its identity changes. A failed status on a new commit qualifies as a new event. A rerun of checks on the same commit can pass through pending without repeating the alert. Each maintainer comment produces at most one alert. Use `alerts --all` for resolved events. All alert history and progress stay in `alerts.sqlite3` under the state directory.

The monitor finishes each page's GitHub requests before opening a write transaction. It saves the alerts and the page position together. A failed transaction leaves the page available for retry. Local workers can record alerts during network requests.

Run `python scripts/benchmark-monitor.py --prs 4200 --repeats 3` from a source checkout to measure local database connections, process CPU time and elapsed time. The script uses simulated GitHub responses and a temporary database. It excludes network requests, inbox rendering and desktop delivery. Measuring energy requires a separate power meter.

Local workers can create alerts through `AlertStore.record(key, message, url=...)` and clear the intervention through `AlertStore.resolve(key)`. Use a stable key that starts with `worker:` for each condition.


## Schedule a Windows inbox

Run this from the trusted source checkout. The installer packages the current CLI under `%LOCALAPPDATA%\OSS Sweep` and registers a limited task for the current interactive Windows account. It requires Python 3.13 or newer with `pythonw.exe` and an authenticated `gh.exe`. It leaves the worker queue and model budgets alone.

```powershell
.\scripts\install-monitor.ps1 -Hours 2 -MaxPages 200
```

The first run is scheduled one interval after installation. Windows repeats the task while you are signed in. It can run on battery and resumes a missed start when available. The task skips overlaps. Use `-Inbox C:\path\PR-Inbox.html` to choose a local report location. Each run replaces the HTML report. The default report lives beside `monitor.pyz`. Open it locally to search and filter. Keep the report private because it can identify private repositories.

A new set of alerts produces a single Windows popup with an option to open the report. The popup expires after 20 seconds. The inbox remains available. You can also inspect the persistent state or manage the task from PowerShell.

```powershell
$name = "OSS Sweep PR monitor ($env:USERNAME)"
Get-ScheduledTaskInfo -TaskName $name
python -I "$env:LOCALAPPDATA\OSS Sweep\monitor.pyz" --state-dir "$env:LOCALAPPDATA\OSS Sweep\monitor" alerts
Disable-ScheduledTask -TaskName $name
Enable-ScheduledTask -TaskName $name
```

Use `-Update` with your selected arguments to replace the installed copy and schedule after a code change. To remove the task, run `Unregister-ScheduledTask -TaskName $name`. Local data remains available. [Worker scheduling on Linux and Windows](RECOVERY.md) uses separate tasks.

### Follow tested updates

Add `-AutoUpdate` to install the managed launcher. This trusts future code from the official repository that passes main branch CI. The first installation needs a working connection to GitHub. Each scheduled run starts the launcher. It checks for a tested revision once per 24 hours and keeps the previous version on a network or verification failure. The existing inbox and alert database keep their paths. A pinned installation remains available if you previously generated `monitor.pyz`.

```powershell
.\scripts\install-monitor.ps1 -Update -AutoUpdate -Hours 2 -MaxPages 200 -Inbox C:\path\PR-Inbox.html
$launcher = "$env:LOCALAPPDATA\OSS Sweep\managed\oss-sweep.py"
python -I $launcher updates status
python -I $launcher --state-dir "$env:LOCALAPPDATA\OSS Sweep\monitor" alerts
```

Use `updates disable` to keep running the current revision. Use `updates rollback` to return to a previous managed revision after an upgrade and suspend checks. Use `updates enable` to resume. Reinstalling the task resets its start time and replaces its actions. Pass the same inbox path and timing options when changing installation modes.
