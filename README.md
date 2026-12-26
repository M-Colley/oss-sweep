# OSS Sweep

![OSS Sweep: contribute LLM capacity to open source with human review](assets/social/oss-sweep-linkedin.png)

Contribute local model compute or an API budget to open source maintenance. Try a demo with no account, configuration, network access or inference credits:

```powershell
python -m oss_sweep demo
```

Requires Python 3.13+. Run commands from this directory using a Python 3.13+ interpreter (`python --version` checks the selected version). OSS Sweep itself uses only Python's standard library; the repositories you select have their own libraries, tools and build requirements. The demo saves a synthetic bug, an example patch and a local snapshot-check report, then prints their paths. No model calls, repository commands or tests run.

## Get the project

```powershell
git clone https://github.com/M-Colley/oss-sweep.git
cd oss-sweep
```

The same repository supplies Codex, Claude Code and Antigravity. Their installers use the same skill and PR guidance.

## Opt into automatic updates

Run the installer from a trusted OSS Sweep checkout or package. Choose a new private directory outside your checkout and working data. This example creates a sibling directory called `oss-sweep-managed`. The initial installation needs GitHub access.

```sh
python -m oss_sweep managed install ../oss-sweep-managed
python -I ../oss-sweep-managed/oss-sweep.py updates status
python -I ../oss-sweep-managed/oss-sweep.py demo
```

Use the printed launcher path with `python -I` for future commands, including scheduled `supervise` or `monitor` runs. Keep your working directory and global `--config` and `--state-dir` options unchanged to reuse existing data. Ordinary `python -m oss_sweep` and `oss-sweep` commands retain their installed version and make no update checks.

The launcher checks for updates on the first eligible invocation every 24 hours. It accepts a newer descendant of the installed version when the official GitHub repository's latest main push passed CI and still matches main. It verifies archive contents against Git blob hashes, tests CLI startup in an isolated interpreter, and switches the active version atomically. This trusts the upstream maintainers, GitHub and their CI workflow. Keep the installation writable only by its owner.

If an automatic check fails, the launcher runs the last verified version and records the failure in `updates status`. A changed local snapshot fails its integrity check. Use `updates rollback` to restore the previous intact version or install into a new directory.

| Launcher arguments | Effect |
| --- | --- |
| `updates status` | Show the active and previous revisions, last check time in Unix seconds, failure flag and update policy. |
| `updates refresh` | Check now, even when automatic checks are disabled. |
| `updates disable` or `updates enable` | Change the automatic check policy. |
| `updates rollback` | Restore the prior snapshot and disable automatic checks until re-enabled. |
| `--no-update COMMAND` | Skip the update check for one invocation. The requested command can still use the network. |

The launcher retains earlier snapshots so running jobs can finish. To reclaim space, stop all users of the installation and remove obsolete version directories after checking the active and previous IDs. Rollback changes the code selection only. Back up worker data before upgrades that change storage formats.

To route a new agent skill through the managed CLI, run `python -I ../oss-sweep-managed/oss-sweep.py skill install` from the trusted workspace. The copied skill instructions and the small launcher stay at their installed versions. Existing skills, developer checkouts, configurations and schedules remain untouched. See [monitor setup](ALERTS.md) for Windows scheduling.

## Help a project with no active maintainer

Use the [90-day stewardship pilot](STEWARDSHIP.md) to confirm downstream demand, find two volunteers, evaluate maintained alternatives and plan a release or migration. Keep submissions to inactive projects paused while their status is unclear.

## Run a multi-PC pilot

Follow [the fleet guide](FLEET.md) to split a GitHub inventory across PCs, reproduce one problem, request a fresh review and check Linux and Windows evidence. Start with a small offline rehearsal from this checkout. The fixture uses local Git commits, simulated model calls and synthetic test evidence.

```sh
python -m unittest discover -s tests -p test_gate.py -v
```

- `fleet` assigns each project to one numbered PC. Workers reuse verified Git blobs and [offline bundles](BUNDLE.md) from existing GitHub, GitLab or Codeberg checkouts.
- [`supervise`](RECOVERY.md) runs bounded batches, waits for allowance resets and isolates uncertain calls after a restart. Use Task Scheduler or a systemd timer to invoke it periodically.
- [`gate permissions --verify` and `gate issue`](PUBLICATION.md) show current grants and preview an attributed bug report. Reuse an existing issue before filing one. An agent discovery needs a maintainer invitation or explicit prior permission for automatic fixes.
- [Clean verification](CLEAN_RUN.md) runs approved Python checks in fresh processes on disposable test hosts. Publication requires the coordinator's latest blind audit and matching Linux and Windows receipts.
- `gate prepare` exports a blind review packet. `gate audit` requests a fresh, budgeted review. `gate check` validates supplied evidence, including a maintainer's design agreement for a feature, and produces a local PR draft.
- [`gate authorize` and `gate publish`](PUBLICATION.md) check project consent, issue demand, the reviewed branch revisions and live GitHub activity. Preview first. Only the trusted coordinator's explicit `--submit` creates a PR. Use `gate reconcile` after a timeout and `gate pause` to withdraw permission.
- [Performance evidence](PERFORMANCE.md) reports paired results and tradeoffs. Publication verifies the fixture hash and regenerates the measurement table.
- [`monitor --desktop --inbox PR-Inbox.html`](ALERTS.md) reads your authored GitHub PRs and saves a searchable intervention list.

## Triage failing checks on a pull request

`ci-triage` compares the failing checks on a pull request with the same checks on recent base branch commits. It also tests whether line annotations fall on lines the pull request added. It uses GET requests through `gh api` and changes nothing.

```sh
python -m oss_sweep ci-triage OWNER/REPO#123
python -m oss_sweep --json ci-triage https://github.com/OWNER/REPO/pull/123
python -m oss_sweep ci-triage --peer-prs 5 OWNER/REPO#123 OWNER/REPO#124
```

Pass several pull requests of one repository in one call. The call then reads each base commit once. Some checks run only on pull requests and have no base result. `--peer-prs 5` compares them with the five latest pull requests by other authors. It reports `fails_on_peer_prs` when the same check fails on most of those with a result, and on at least two.

Each failing check gets one verdict, such as `added_lines`, `also_fails_on_base`, `stale_pr_run` or `no_baseline`. `stale_pr_run` means that the check passed on the base branch after it failed on the pull request. A verdict guides the next inspection and does not prove the cause of a failure. See the [workflow notes](skills/oss-sweep/references/workflows.md#triage-failing-checks-on-a-pull-request).

## Use it as an agent skill

Install the included workflow for Codex:

```powershell
python -m oss_sweep skill install
```

Then invoke it in your agent:

```text
$oss-sweep Review my selected repositories, fix one verified issue and prepare a local PR draft with the validation and dependency status.
```

The skill defaults to the current agent's model. It includes issue/PR deduplication, existing labels, upstream blockers, meaningful tests, independent review and concise PR descriptions. Publication follows the user's requested scope; a local PR draft does not publish anything. Physical-model assumptions need relevant expert validation.

For other hosts, choose one installation target:

```powershell
python -m oss_sweep skill install --agent claude
python -m oss_sweep skill install --agent antigravity
```

Codex uses `$oss-sweep`; Claude Code and Antigravity use `/oss-sweep`. Current default personal directories are `~/.agents/skills`, `~/.claude/skills` and `~/.gemini/config/skills`, respectively. If the skill is not listed, refresh the host's skills or start a new session. See the official [Codex](https://learn.chatgpt.com/docs/build-skills), [Claude Code](https://code.claude.com/docs/en/skills) and [Antigravity](https://antigravity.google/docs/skills) documentation.

The portable source is [skills/oss-sweep/SKILL.md](skills/oss-sweep/SKILL.md). `skill show` displays the source and target. Existing installed skills are preserved; use an explicit `--path` for another location. `--workspace PATH` selects a shared data workspace when installing. The launcher keeps that workspace across sessions so changing the agent's working directory does not silently create another budget ledger. Local installation pointers stay out of source control.

No additional model API key is needed for current-agent reviews. This does not add automatic background dispatch or percentage-based host quota enforcement. See [INTEGRATIONS.md](INTEGRATIONS.md) for the CLI and file-exchange alternatives.

## Choose repositories

Save projects in a named group, using GitHub names or clone URLs:

```powershell
python -m oss_sweep repos add OWNER/REPO https://github.com/ANOTHER/REPO git@github.com:THIRD/REPO.git --group my-libraries
python -m oss_sweep repos list --group my-libraries
python -m oss_sweep repos import repositories.txt --group my-libraries
```

Replace the example names with your chosen projects. A text import contains one repository per line; blank lines and `#` comment lines are ignored. Imports also accept a JSON array of names/URLs, saved discovery JSON, or an existing repository registry, merging its repositories into the selected group. `repos` alone lists your saved groups; `repos remove OWNER/REPO --group my-libraries` removes a membership.

See [examples/repositories.txt](examples/repositories.txt) for a small import example. For a renamed or transferred repository, use the current owner/name shown on its GitHub page.

Add persistent exclusions to the configuration file selected by `--config`. Use a repository name or GitHub URL to exclude one project, or `OWNER/*` to exclude every repository owned by an account or organization.

```toml
[repositories]
exclude = ["example-org/example-project", "another-org/*"]
```

`prepare`, `issues`, and `upgrade-libs` apply these exclusions to explicit repositories and saved groups before counting the repository limit. Use `--exclude` to add exclusions for one invocation. Discovery saves the full candidate group, including repositories found with `--starred-by`. Task selection leaves that group intact.

Use exact issue references to hold individual issues out of an `issues` campaign.

```toml
[issues]
exclude = ["example-org/example-project#42"]
```

Live and cached campaigns report matching issues as skipped before checking linked PRs, preparing tasks, or queueing work. Remove an entry when its hold is resolved.

The shareable list lives in `oss-sweep-repos.json` beside your configuration path. Use global `--repos-file PATH` to choose another list. Repository selection does not require initialization, a model, or an API key.

Save a bounded search directly into a group:

```powershell
python -m oss_sweep discover --query 'language:Python topic:python-library stars:10..500 archived:false fork:false' --limit 20 --group python-libraries
```

`discover --group NAME` saves its results; `--save` without a group uses `default`. Search coverage is reported, since GitHub cannot return every matching repository through one query.

Use a GitHub account's public stars as the source for a candidate group:

```powershell
python -m oss_sweep discover --starred-by USER --limit 100 --group starred
```

Starred discovery lists active public repositories in reverse order of when the user starred them and skips forks. When a limit stops the listing, resume with the reported `--start-page` and `--start-offset` for the same user. Star changes can shift those positions between runs. Saving adds memberships to the group. Use a separate `--repos-file` or save to `--out` for additional batches once a registry reaches its 1,000-repository capacity. Check licenses, contribution policies and any maintainer opt-outs before selecting issues.

### Check new stars every week

`--new` lists only the repositories starred since the previous `--new` check for that user and state directory. The first check covers the last seven days. Saving into a group gives a work list for the issue inventory.

```powershell
python -m oss_sweep discover --starred-by USER --new --limit 100 --group new-stars
python -m oss_sweep issues --group new-stars --skip-assigned --skip-linked-prs
```

Each check records its position in `stars.sqlite3` under the state directory after the group and `--out` file hold the batch. The next check starts there, so a skipped week leaves no gap. Beyond `--limit`, the oldest new stars come first and the next check continues with the rest. Use `--since YYYY-MM-DD` for a one-off window that leaves the position unchanged. After triage, `repos remove OWNER/REPO --group new-stars` keeps the group within the inventory's `--repo-limit`.

This task runs the check every Monday at 09:00 while you are signed in, and on the next sign-in after a missed run. Run it from the directory that holds your configuration.

```powershell
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$pythonw = Join-Path (Split-Path (Get-Command python.exe).Source) 'pythonw.exe'
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9am
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
$action = New-ScheduledTaskAction -Execute $pythonw -Argument '-m oss_sweep discover --starred-by USER --new --limit 100 --group new-stars' -WorkingDirectory (Get-Location).Path
Register-ScheduledTask -TaskName 'OSS Sweep new stars' -Action $action -Trigger $trigger -Settings $settings -Principal $principal
```

On Linux, adapt the [systemd example](RECOVERY.md#linux-systemd-user-timer) with this `ExecStart` command, `OnCalendar=weekly` and `Persistent=true`.

## Check a pull request limit

```powershell
python -m oss_sweep pr-limit OWNER/REPO --author USER --limit 5 --json
python -m oss_sweep pr-limit OWNER/REPO --author USER --limit 10 --since 2026-12-01T18:00:00Z --json
```

The command reads the repository's pull requests in creation order and counts drafts, closed PRs and merged PRs from the requested author. The default window is the current UTC date. Pass `--since YYYY-MM-DD` to count from that date's UTC midnight, or supply a timestamp with seconds and a `Z` or `+00:00` suffix. The selected start and the check's UTC start time are inclusive. When both a daily and a campaign cap apply, run both checks.

The command exits with `0` if capacity remains, `1` if the limit is reached, and `2` if it cannot verify the count. It reserves no slots. Use the [publication coordinator](PUBLICATION.md) for shared campaigns.

## Check a design agreement

```powershell
python -m oss_sweep pr-design OWNER/REPO --issue 7 --agreement https://github.com/OWNER/REPO/issues/7#issuecomment-123 --author USER --json
```

Run this check before opening a pull request that adds a feature or settles an open design choice. The agreement must be the issue itself or one of its comments. Its author must be a person with the author association `OWNER`, `MEMBER` or `COLLABORATOR` and a different account from `--author`. The command exits with `0` when these conditions hold, `1` when they fail, and `2` when it cannot read GitHub. The author and the independent reviewer confirm that the comment endorses the implemented design.

## Scan issues and prepare fixes

Inventory a repository's issues, then prepare a bounded batch for a configured worker:

```powershell
python -m oss_sweep issues OWNER/REPO --all
python -m oss_sweep issues OWNER/REPO --from-cache --enqueue --max-tasks 20
python -m oss_sweep worker --dry-run
python -m oss_sweep worker --max-jobs 5
```

The first two commands make no model calls. The worker commands require the provider/budget setup described below. To use your current Codex, Claude Code or Antigravity agent instead, choose `--prepare` without `--enqueue`, then export the returned task paths using [the agent workflow](INTEGRATIONS.md). No inference configuration is needed for inventory or preparation.

By default, `issues` inventories up to 20 open issues per repository. `--all` paginates the repository API beyond the search API's 1,000-result limit, with at most 100 pages per repository per run. Coverage, truncation and resume cursors remain visible. This enumerates matching issues; it does not mean an LLM has reviewed or fixed them all.

Use saved selections, combine groups or narrow the issue filters:

```powershell
python -m oss_sweep issues --group my-libraries --exclude OWNER/REPO --repo-limit 20 --all
python -m oss_sweep issues OWNER/REPO --state open --label bug --label packaging --prepare --max-tasks 5
```

`--repo-limit` caps selected repositories separately from task counts. `--state` accepts `open`, `closed` or `all`; repeated `--label` filters require all labels to match. Repeat `--issue N` to select issue numbers directly. Issue bodies and comments are bounded; preparation includes up to three comments by default, configurable with `--comments` up to five. Add `--file path/to/source.py` and `--file tests/test_source.py` when relevant context is missing.

Use `issues OWNER/REPO --newest-first --limit 20` to start with the most recently created GitHub issues. Cached batches and bounded link checks prioritize higher issue numbers with the same flag.

Pages are checkpointed in a local SQLite catalog under the selected state directory. When coverage is partial, repeat the command with the same selection, filters and order and add `--resume`. Manual cursors use `--start-page` (default 1) and `--start-offset` (default 0). `--max-pages` can lower the per-run bound, up to 100. A rate limit stops the batch. After GitHub's indicated delay, the reported next command retries the original selection and filters. Set `GITHUB_TOKEN` or `GH_TOKEN` for larger public scans within GitHub's rate limits.

Issue inventories and preparation reports show the assignment status from GitHub or the cached record. The JSON `assignees` field includes the total and up to ten public logins. A total of zero means the issue was unassigned when read. A `null` field means the assignment is unknown, including older cache records without this information.

Add `--skip-assigned` to an inventory to show issues with a known unassigned status. The same flag filters issues before taking a source snapshot or queuing a task. Issues excluded by assignment leave task slots available. Live scans use the assignment from the inventory response. Cached runs recheck current issue state, labels and assignees, with five lookups per `--max-tasks` slot and a cap of 1,000 per invocation. When the cache lookup budget is exhausted, use the commands in `assignment_checks.continuations` to check later issues.

`--from-cache` considers all matching local issue records without enumeration HTTP calls; the live scan's `--limit` does not truncate this cached preparation. New task preparation re-fetches current issue state/labels and can read comments/source, skipping issues that no longer match. This is not a fully offline preparation mode.

Add `--skip-linked-prs` to an inventory to list only issues where the check did not find an open linked PR. Combine it with `--prepare` or `--enqueue` to apply the same check before saving a task. In standalone screening, `--max-tasks` bounds issue checks across repositories. The report identifies skipped, failed and deferred checks separately. The check recognizes closing links and same-repository timeline references that claim the work in the current PR description or title. Examples include `solving #4` in the description and `Fix deferred input batching (#4)` in the title. For open PRs, it also recognizes a checked `Related to #4` entry under a `Related Issue` heading. The scan checks PR links that GitHub resolves in the issue description and the ten newest comments. An open PR in the same repository qualifies when the issue description proposes it as a fix. A visible comment qualifies when it contains a standalone PR announcement and its author opened the PR. The lookup checks at most five distinct PRs from the description and comments combined. When there is no open linked PR, the report includes the newest merged claim found in those timeline references, with its target branch and merge time. The issue remains available for review in both modes. Check whether the merge addressed the problem on the current branch. Review ordinary mentions, PR comments, and other possible overlap manually before publishing.

The check uses `GITHUB_TOKEN` or `GH_TOKEN` and counts each issue checked toward `--max-tasks`. It reads up to three pages of timeline references per issue. The report includes one linked open PR for each issue skipped. When work is deferred, the report gives a cached continuation command that starts after the last attempt. A failed or incomplete lookup leaves the issue available for a later retry by issue number. When both filters are enabled, the assignment check runs first.

When the scan finds no confirmed work claim for an issue, `pull_request_references` lists public open or merged PRs whose current descriptions visibly link to that issue. It also lists same-repository PRs that closed without merging so you can review previous attempts. JSON marks PRs in another repository with `"source": "cross_repository"`. Check whether they fix an upstream dependency before starting work. The report also includes links in the issue description to open or merged PRs in the same repository. A reference leaves the issue eligible for preparation and flags the PR for manual review.

Add `--include-pr-title-references` with `--skip-linked-prs` to also find bare issue numbers such as `(#31)` in open PR titles. The advisory reads up to 100 of the most recently updated open PR titles per repository. JSON marks these references with `"source": "title"`. Review the linked PR before starting a patch.

`--skip-linked-prs` also uses the remaining PR lookup capacity to show open and merged pull requests cited in visible issue comments. Read these references before starting work. JSON marks them with `"source": "comment"`. The first issue query also checks up to five direct references to commits in the issue repository and up to three associated PRs per commit. It reports public open or merged PRs in the same repository with `"source": "commit"`.

Repeated `--prepare` batches skip previously prepared issues, advancing to later work. `--enqueue` can reuse and queue prepared tasks that have not yet been enqueued without rebuilding their source context. Such tasks keep their original issue/source snapshot; a comment update does not automatically create another job. Use `--refresh` explicitly to regenerate context and pin source again.

`prepare`, `issues --prepare`, `issues --enqueue`, and `upgrade-libs` use each repository's default branch for source. Pass `--base-branch dev` when the project requires work against `dev`. The task records the requested branch and its pinned commit. Use `--refresh` when changing the branch for an already prepared issue.

Preparation failures are recorded separately and skipped in later batches, so one unresolved failure cannot keep other issues out of the batch. Retry deliberately with `issues OWNER/REPO --issue N --prepare --refresh`, replacing `N` with the affected issue number. The same refresh flag regenerates previously prepared work; older queued snapshots remain unchanged.

Issue link screening reports GitHub pull request creation restrictions for repositories with matching issues. These notices appear alongside issue coverage and in each repository's `publication_hints` JSON field when applicable.

`--max-tasks` defaults to 20 across the entire invocation. It bounds preparation attempts, including open PR checks when `--skip-linked-prs` is set. `--enqueue` implies preparation; previously queued work is not automatically replayed. `--out PATH` selects the scan manifest, with coverage and prepared task paths. `--dry-run` saves no manifest/task files and updates neither issue catalog nor queue, while still allowing evidence reads.

Issue lists include questions, feature requests, blocked work and reports already addressed elsewhere. Related PRs and upstream dependencies still need host-agent triage; the CLI does not verify all PRs automatically. If context or evidence is insufficient, return an empty diff and explain the gap. The CLI does not apply fixes, execute project tests or post PRs. When requested, the host agent can implement a focused fix in an authorized checkout and run actual project checks before preparing a contribution.

Search PR titles and descriptions for a distinctive phrase or code identifier when the issue has no explicit PR link:

```powershell
python -m oss_sweep --json pr-search OWNER/REPO "identifier_from_the_issue"
```

The search includes open, merged and closed PRs. It reads one page of up to 20 matches by default. Use the reported next page with the same limit to continue. GitHub can lag recent updates and caps indexed results at 1,000. Open the relevant PRs to verify whether their changes address the issue.

## Read feedback on previous pull requests

Before starting work in a repository, review conversation comments, submitted reviews, and inline review comments on pull requests from the contributing account.

```powershell
python -m oss_sweep pr-feedback OWNER/REPO --author LOGIN
python -m oss_sweep --json pr-feedback OWNER/REPO --author LOGIN --limit 10 --page 2 --max-pages 3
python -m oss_sweep pr-feedback OWNER/REPO --author LOGIN --pull-request 75 --pull-request 76
```

GitHub search selects pull requests in every state by update time. `--limit` sets the number of indexed pull requests per search page and defaults to five. Use the reported next search page with the same limit. GitHub can lag recent updates and caps search at 1,000 results. If GitHub returns a pull request from another author, the command lists it under `search.skipped_author_matches` and skips its feedback.

Use `--pull-request NUMBER` to read a known PR directly before GitHub has indexed it. Repeat the option for up to 20 distinct PRs. Each PR must belong to the requested repository and author. The result covers the selected numbers.

The command reads each feedback source in GitHub's order and follows pagination within the `--max-pages` bound, which defaults to two pages of 50 entries per source and pull request. Each invocation uses at most 50 requests and stops on GitHub HTTP 403 or 429. Bodies are capped at 1,500 characters. Partial reads report missing pages, shortened entries, or request failures and exit with status 2. Use the entry links for full discussions. The command needs no local configuration and makes only GitHub reads.

## Plan library upgrades

Prepare dependency work for a group and inspect it before generating proposals:

```powershell
python -m oss_sweep upgrade-libs --group my-libraries --python 3.15 --dry-run
python -m oss_sweep upgrade-libs --group my-libraries --python 3.15 --enqueue
python -m oss_sweep queue
```

This reads pinned source manifests and public PyPI/npm release metadata, then prepares tasks for review. The first command saves no task and queues nothing, including when `--enqueue` is also supplied. These planning commands need no configuration or inference account; missing configuration uses default source limits. A configured worker or an external agent can later produce the proposals. See [agent integrations](INTEGRATIONS.md) for Codex, Claude Code and Antigravity workflows and their official documentation.

You can also name repositories directly, combine groups, exclude a project, or focus on packages:

```powershell
python -m oss_sweep upgrade-libs OWNER/REPO --package numpy,requests --python 3.15 --out .oss-sweep/dependency-task.json
python -m oss_sweep upgrade-deps --group python-libraries --group my-libraries --exclude OWNER/REPO --package pypi:numpy --limit 40
```

`upgrade-deps` is an alias. Repeat `--package` or separate names with commas; optional prefixes include `python:`/`pypi:`, `node:`/`npm:` and `unity:`. By default, proposals preserve existing major versions and the project's minimum Python version. Use `--allow-major` to request migration proposals with breaking changes explained. `--python 3.15` adds a compatibility requirement for Python dependencies.

Explicit repositories and selected groups are combined and deduplicated. With neither, `prepare` and `upgrade-libs` use all saved repositories. Both default to a maximum selection of 20; use `--limit` up to 100. An oversized selection produces an error instead of silently dropping projects. `--out` names one task file and requires a single selected repository.

Release checks default to `--check-latest`, with at most 20 unique registry lookups across the invocation; `--max-lookups` accepts 0–100. Candidates are metadata, not proof of compatibility or a resolved upgrade. Unsupported versions, lookup failures, dynamic declarations and missing context remain visible. Unity manifests are inventoried, but Unity package/Editor targets are not automatically verified. With insufficient version evidence, the reviewer must explain what is missing and return an empty diff rather than guess.

`--offline` skips package registries only: GitHub source reads still need a connection. No planning command installs project dependencies, regenerates lockfiles, modifies source repositories, or calls a model. Proposed upgrades need the project's package manager, regression tests and CI/build validation before use.

Repositories without matching supported declarations are reported as skipped and are never queued for a paid no-op review. Static inventory joins continued requirements lines and retains their environment markers without evaluating them.

## Start a local worker

Start Ollama and replace `YOUR_INSTALLED_MODEL` with the exact name of a model you already have installed:

```powershell
python -m oss_sweep init --provider ollama --model YOUR_INSTALLED_MODEL --weekly-tokens 100000 --weekly-usd 0 --weekly-jobs 10
python -m oss_sweep doctor
```

`init` creates `oss-sweep.toml` and refuses to overwrite existing policy. If already initialized, use `configure --provider ollama --model YOUR_INSTALLED_MODEL` instead. `configure` changes only requested settings and preserves the others, including context limits.

`doctor` checks configuration and budget settings. For Ollama it reads the local installed-model list; for OpenAI it checks local key/rate setup without an inference request. Follow its next-step guidance to resolve a problem.

Prepare a task for a real public repository, replacing `OWNER/REPO` and selecting relevant files:

```powershell
python -m oss_sweep prepare OWNER/REPO --kind python-wheel --target 3.15 --objective 'Propose the changes needed to build and test wheels on Python 3.15.' --file pyproject.toml --enqueue
python -m oss_sweep worker --dry-run
python -m oss_sweep worker
python -m oss_sweep queue
python -m oss_sweep budget
```

Preparation saves a commit-pinned source bundle and queues its immutable snapshot. The dry run previews the selected work and budget estimate without claiming tasks or calling a model. `worker` processes one queued task by default. Follow its printed report and proposed-diff paths to review the result.

Add `--file path/to/source.py` and `--file tests/test_source.py` when they establish the problem. GitHub task preparation includes applicable `AGENTS.md` files from the pinned commit when they fit the source limits. Check the omission list and read any excluded guidance before changing source. Other kinds are `bugfix`, `performance`, `dependency-upgrade` and `unity-upgrade`. Unity Editor work requires an explicit target version. Use `upgrade-libs` for dependency inventory and release-evidence preparation.

## What works today

- Bounded GitHub repository search with explicit relevance queries and visible search coverage.
- Shareable repository lists, named groups, URL/file imports and saved discovery results.
- Resumable GitHub issue inventories, bounded issue/comment context and issue-linked task batches.
- Commit-pinned source bundles with content hashes, context limits and deterministic task IDs.
- Dependency-upgrade planning with static Python/Node/Unity inventory and bounded PyPI/npm release candidates.
- Bug-fix, performance, Python-wheel and Unity-upgrade task types with static investigation hints.
- Local Ollama and OpenAI Responses API-key adapters; manual prompt export/result import for other agents.
- A portable agent skill with shared-workspace installation and PR review guidance.
- Transactional SQLite weekly token, estimated USD and job budgets, including concurrent reservations.
- A persistent local task queue, atomic claims and bounded single-task/batch workers.
- Guided initialization/configuration, non-inference diagnostics and readable summaries with explicit JSON output.
- Local JSON reports and proposed diffs; exact text-context checks against the selected source snapshot.

OSS Sweep prepares proposals and checks externally supplied review records. A host agent or isolated CI runner applies changes and runs project tests. Proposal reports retain `not_run` for checks the CLI did not execute. [The roadmap](ARCHITECTURE.md) covers hosted coordination, sandboxed runners and subscription sign-in.

## Queue and batch work

Queue existing task files or a directory containing them; directory imports are limited to 100 task files:

```powershell
python -m oss_sweep enqueue .oss-sweep/tasks
python -m oss_sweep worker --max-jobs 10 --dry-run
python -m oss_sweep worker --max-jobs 10
python -m oss_sweep queue show TASK_ID
```

Duplicate IDs preserve the original task and state; enqueueing completed work does not run it again. The queue and budget persist in separate SQLite files under `.oss-sweep`. Concurrent workers sharing that directory claim work atomically and use the same ledger.

To wait for new work for a bounded period:

```powershell
python -m oss_sweep worker --watch --max-jobs 10 --max-seconds 300 --poll-seconds 5
```

The time bound governs waiting and dispatch. A model request can continue after a connection timeout, so this cannot establish a provider spending deadline.

Provider failures stop a `worker` batch and leave remaining tasks queued. The ordinary worker makes no automatic retries. The [scheduled supervisor](RECOVERY.md) can defer weekly budget blocks and retry explicit HTTP 429 refusals with separate reservations.

| Queue state | Next step |
| --- | --- |
| `queued` | Run `worker`, or use `queue cancel TASK_ID` |
| `completed` | Review the proposal and its validation requirements |
| `blocked` / `interrupted` | Allow scheduled waits to finish. Use `queue retry TASK_ID` for a confirmed pre-inference block after correcting its cause. |
| `running` | Let live requests finish. The next supervisor isolates its abandoned claims. Use `queue recover TASK_ID` after confirming an ordinary worker crashed. |
| `failed` / `needs_review` | Inspect artifacts and provider usage; these states never replay automatically |

Recovery changes running work to `needs_review` without dispatching another request. `queue retry` accepts only confirmed pre-inference blocked/interrupted work. Running tasks cannot be cancelled through the queue.

Commands show readable summaries by default. Scripts must request JSON explicitly; `--json` works before or after the subcommand:

```powershell
python -m oss_sweep --json queue
python -m oss_sweep budget --json
python -m oss_sweep queue show TASK_ID --out .oss-sweep/task-details.json
```

Artifact paths are absolute. Optionally install with `python -m pip install -e .`, then use `oss-sweep`. Global `--config PATH`, `--state-dir PATH` and `--repos-file PATH` select another policy, worker state directory and repository list.

## Find and prepare work

Start with narrow, explicit searches. A star range can help surface smaller projects; it is not a measure of project quality.

```powershell
python -m oss_sweep discover --query 'language:Python topic:python-library stars:10..500 archived:false fork:false' --limit 20 --out .oss-sweep/candidates.json
python -m oss_sweep prepare OWNER/REPO --kind python-wheel --target 3.15 --objective 'Identify the changes needed to build and test wheels on Python 3.15.' --file pyproject.toml
python -m oss_sweep prepare --group python-libraries --kind python-wheel --target 3.15 --objective 'Propose and explain the changes needed for Python 3.15 wheel builds and tests.' --enqueue
```

Discovery, preparation, export/import and enqueueing work before initialization with default source limits. Replace `OWNER/REPO` with a real repository; the group example uses repositories saved in the earlier recipe. Add `--enqueue` to save and queue tasks directly, or use their returned paths with `enqueue`, `export-task` or a configured one-off `review`. Generic `prepare` accepts multiple repository arguments, repeated `--group` and `--exclude`, using the same selection limit as `upgrade-libs`.

OSS Sweep uses `GITHUB_TOKEN` for GitHub reads and falls back to `GH_TOKEN` when `GITHUB_TOKEN` is unset or empty. Set either token in the environment that launches OSS Sweep. Public reads also work without a token within GitHub's rate limits. Discovery returns at most 1,000 search results and makes at most ten search requests. Filters, search truncation and request counts are visible. This cannot enumerate every relevant repository. Source preparation downloads only regular UTF-8 files within configured byte limits; task metadata is separately bounded. Automatic selection is a starting point, not a complete code review.

## API and manual alternatives

To switch existing configuration to paid OpenAI API usage, choose an available model and replace the rate placeholders with its current numeric USD-per-million prices:

```powershell
python -m oss_sweep configure --provider openai --model YOUR_AVAILABLE_MODEL --weekly-usd 5 --input-rate INPUT_USD_PER_MILLION --output-rate OUTPUT_USD_PER_MILLION
python -m oss_sweep doctor
```

Run plain `init` first if no configuration exists. Set `OPENAI_API_KEY` in your environment before inference. Both rates must be positive. Each review makes one Responses request, without silent retries or billing fallbacks. Ollama endpoints must be HTTP loopback addresses.

For another local or hosted agent, prepare a task and exchange its prompt/result without creating an inference configuration:

```powershell
python -m oss_sweep export-task TASK_PATH
python -m oss_sweep import-result TASK_PATH --result RESULT_JSON_PATH
```

No `init` or provider key is required for this exchange. External model usage is untracked; this ledger cannot constrain calls made in another application. [INTEGRATIONS.md](INTEGRATIONS.md) provides complete host-agent recipes, billing distinctions and official documentation links. The available integration is the CLI/file exchange; OSS Sweep ships no MCP server. Configured one-off automated reviews remain available through `review TASK_PATH`, with `--dry-run` for a preview.

## Budget semantics

Change selected caps without resetting your provider or other settings:

```powershell
python -m oss_sweep configure --weekly-tokens 200000 --weekly-jobs 20
python -m oss_sweep budget
```

```toml
[budget]
weekly_tokens = 100000
weekly_usd = "5.00"
weekly_jobs = 10
```

These are independent local caps, resetting Monday at 00:00 UTC. All processes sharing the same database account against the same allowance. Separate installations or databases do not share a budget.

Before inference, the worker reserves a generous input-token estimate plus the configured maximum output and estimated cost. It settles measured usage when available, including usage attached to unsuccessful responses. An ambiguous failure charges the full reservation; a process crash leaves a pending reservation. Pending reservations carry into the current week until settled. For a deliberate rerun, use `review TASK_PATH --attempt LABEL`; the same task/model/attempt is not billed twice by accidental reruns.

Actual usage above the reservation is recorded as debt and can block subsequent work. Price changes, provider behavior and inference continuing after a connection timeout mean this ledger is a scheduling control, not a guaranteed provider billing ceiling. Provider account limits remain the additional control for real spending. Cached-token discounts are conservatively charged at the configured input rate.

**A percentage of a ChatGPT weekly subscription allowance is a separate integration.** Official documentation describes eligible open source/local apps using Sign in with ChatGPT with provider-managed app limits. That adapter is planned and is not implemented here. A locally entered token budget does not measure a percentage of your ChatGPT quota. Preview limitations also prevent promising a locally enforced output-token ceiling on that subscription route. [Official overview](https://developers.openai.com/siwc/token-sharing-open-source), [app usage controls](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions), [preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)

## Review quality and validation

A `matches_snapshot` patch status means the old text matches the bounded task bundle. New paths are checked only against that bundle. It does not establish repository-wide applicability, correctness, test success or permission to submit upstream. Source hashes detect accidental bundle changes; they do not authenticate a volunteer or prove a repository's ownership.

Wheel work needs interpreter/ABI/platform-specific installation and test evidence. `py3` and eligible `abi3` wheels can already satisfy Python 3.15; an absent `cp315` filename is insufficient. Unity work needs a suitable Editor, package/asset checks and target builds. Performance work needs repeatable before/after measurements.

The community goal is maintainer-requested work distributed to volunteers who keep their own credentials and budgets, with capacity for smaller projects. The next milestones are a sandboxed Python compatibility pilot, supported subscription sign-in, shared coordination and independently validated results. Maintainer-authorized draft PR publication follows that validation pipeline.

## Development

```powershell
python -m unittest discover -s tests -v
```

Tests use temporary state, mocked transports and a simulated model on loopback HTTP; they do not spend inference credits. See [ARCHITECTURE.md](ARCHITECTURE.md) for consent, contributor budgets, fair scheduling, credential boundaries, acceptance evidence and the distributed-service roadmap.

MIT licensed. See [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidance.
