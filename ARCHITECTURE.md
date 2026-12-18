# OSS Sweep architecture and roadmap

OSS Sweep aims to let people contribute model inference and local compute to useful open source maintenance. Volunteers keep control of their accounts, budgets, and machines; maintainers control which changes reach their repositories.

This document defines the design and release boundaries. The README and CLI help are the references for available commands. A generated patch is a proposal until an appropriate build, test, and human review process validates it.

## Local MVP boundary

The initial scope is a Python 3.13+ CLI using the standard library:

| Local baseline | Later stages |
| --- | --- |
| Discover public repositories through explicit GitHub queries | Shared campaign registry and dependency-aware discovery |
| Partition GitHub inventories into stable local batches and record consent on one coordinator | Authenticated maintainer enrollment and shared campaign ownership |
| Inventory GitHub issues with resumable coverage and prepare issue-linked tasks | Independently verified issue triage and upstream PR/dependency analysis |
| Verify cached GitHub blobs and prepare offline GitHub, GitLab and Codeberg bundles | Sandboxed checkout, build, and test workers |
| Inventory dependency declarations and attach bounded public PyPI/npm release metadata | Constraint resolution, generated lockfiles and validated migrations |
| Persist immutable tasks and supervise bounded batches across restarts | Shared scheduling across contributor installations |
| Produce local reports and proposed unified diffs with Ollama or an OpenAI API key | Iterative repair with independently checked acceptance evidence |
| Export/import tasks for a manually operated external agent, including Codex | Supported provider OAuth integrations |
| Account for weekly tokens, USD, and jobs in local SQLite | Coordinator leases, contributor identities, and verifiable result exchange |
| Check independent reviews and external evidence, reserve local slots and monitor authored GitHub PRs | Maintainer-authorized draft PR submission |

The local usability milestone provides a one-command offline demo, saved repository groups, guided provider/budget configuration, a non-inference `doctor`, readable output, explicit JSON output, multi-repository preparation, resumable issue inventories, dependency-upgrade planning, task exchange and bounded single-task or batch workers. Source planning and task exchange can run before initialization with default source limits. Model-backed workers require local provider/budget policy. The default worker processes one task; watching for new work is explicit and bounded.

The tool itself has no third-party runtime dependencies. Selected projects retain their own package managers, libraries, Editor requirements and validation environments. Static hints and registry candidates are leads for investigation; they do not establish a bug, compatible dependency set, absent wheel or successful engine upgrade. The local scope excludes repository command execution, automatic patch application, OAuth, upstream mutations and a hosted coordinator.

## Workflow and ownership

```text
Contributor policy + saved repository groups + discovery queries
                 |
         Repository candidates
                 |
       Optional issue inventory + coverage checkpoint
                 |
       Commit-pinned task package + bounded release evidence
                 |
      Immutable local SQLite queue
                 |
       Local budget admission
                 |
     Local model / frontier provider / manual agent
                 |
       Review + proposed patch
                 |
     Host implementation + independent review + external test results
                 |
       Evidence check + local draft + coordinator reservation
                 |
       Authorized publisher + read-only PR monitoring
```

Each task should carry repository identity, commit SHA, campaign and target versions, selected source paths and hashes, omitted-file information, acceptance criteria, and a schema version. Issue-linked tasks also preserve bounded issue/discussion context and its coverage. Results should retain the task identity, model/provider, usage, patch, uncertainty, and validation evidence. Truncated context must remain visible so a reviewer can judge coverage.

Repository files, issues, and model output are untrusted input. They cannot expand the worker's permissions, change its budget, select credentials, or authorize publication. A coordinator should distribute task descriptions and evidence, while each volunteer authorizes and runs inference locally. Account credentials must remain outside task packages and model prompts.

Agents with terminal access can use the same CLI and explicit JSON output, or reason over exported task prompts and return proposal JSON. Those external calls use the host agent's account and limits; the local ledger cannot govern them. [INTEGRATIONS.md](INTEGRATIONS.md) documents Codex, Claude Code and Antigravity workflows with official references. The CLI is not an MCP server; a native MCP adapter remains future work.

## Local queue and worker contract

`queue.sqlite3` stores canonical task snapshots rather than mutable file references. Task IDs deduplicate across every state: adding the same task preserves its original snapshot and status. `budget.sqlite3` accounts for inference separately. SQLite transactions serialize FIFO claims and budget admission across processes sharing the same state directory.

The local states are `queued`, `running`, `completed`, `blocked`, `interrupted`, `failed`, `needs_review` and `cancelled`. Only the current running owner may finish a claim. A successful proposal becomes `completed`; this describes proposal generation, not a verified repository fix. Invalid or uncertain results retain their usage and review artifacts for inspection.

Failed, completed and review-required tasks do not replay on worker restarts or duplicate enqueue. A crashed worker may already have sent a billable request. Explicit recovery moves ordinary running jobs to `needs_review`. The [supervisor](RECOVERY.md) holds a separate local SQLite writer lock and recovers only its own abandoned claims. It checkpoints weekly waits and explicit HTTP 429 refusals before releasing a blocked claim. Each of the two permitted provider retries needs a distinct reservation.

Dry runs inspect the selected batch and estimate aggregate admission without claiming tasks or calling a model. Normal workers dispatch one task by default, with an explicit maximum for batches. Watch mode also bounds waiting/dispatch time and polling; it cannot bound an already running provider request. `doctor` checks local configuration, reads Ollama's installed-model list when selected, and checks API-key/rate setup offline for OpenAI.

Readable output is the default interface for people; `--json` is the explicit machine interface. Errors should identify the affected task and a useful next action. Result summaries expose report and proposed-diff paths. `configure` changes requested settings without overwriting other policy; initialization refuses to replace an existing configuration. Neither interface may imply that suggested validation commands have run.

## Repository selection and consent

The [fleet pilot](FLEET.md) partitions an inventory by rendezvous hashing. A numbered worker owns each repository until the plan changes. Each PC stores immutable, hash-verified source blobs in `source.sqlite3`. Transactional counters track payload bytes and entry count. Eviction removes least recently used entries in batches. The 64 MiB payload ceiling excludes SQLite overhead and task artifacts.

One operator owns `gate.sqlite3`. Review and validation records bind to the project, task, base, head and SHA-256 patch digest. Feature evidence also links a maintainer's design agreement on the issue, and the gate checks its author's association on GitHub. A reservation transaction checks enrollment and subtracts both recorded slots and operator-reported outside submissions from a daily project allowance of at most ten. Duplicate candidates, heads and digests remain blocked across days. Copies of the database would admit conflicting reservations. The operator verifies consent, log authenticity and submission counts. A separate publisher enforces the approved revision at submission time.

The [intervention monitor](ALERTS.md) checkpoints its GitHub scan and saves local alert history. Each worker's exception inbox stays on that machine. A future network service would need authenticated aggregation.

The local repository registry is `oss-sweep-repos.json` beside the selected configuration path, or the global `--repos-file` override. It stores normalized GitHub repository names in named groups, separate from credentials, model policy and worker databases. `repos add` accepts names, HTTPS repository URLs and GitHub SSH clone addresses. Imports accept line-based text, JSON arrays, discovery output and another registry, merging repositories into the chosen group. Mutations are bounded and atomic; selection deduplicates memberships across groups.

Discovery can save results directly: `--save` uses the default group and `--group NAME` saves into that group. `prepare` and `upgrade-libs` combine explicit repositories and requested groups, then apply exclusions. Without either, they use the saved selection. The default limit is 20 repositories, configurable up to 100; oversized selections fail instead of silently truncating. A single `--out` destination requires one selected repository. Per-repository preparation failures remain visible in campaign output.

Discovery combines explicit repositories with user-selected topics/languages; package-to-source mappings remain future work. GitHub search returns at most 1,000 results per query and can mark results incomplete. Partition broad searches, keep provenance, report coverage, and honor rate-limit headers rather than claiming an exhaustive crawl. [GitHub search](https://docs.github.com/en/rest/search/search), [API practices](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)

For shared campaigns, use verified maintainer enrollment with accepted task types, target versions, AI-contribution policy, and submission limits. Provide pause and withdrawal controls. Public discovery alone should not authorize automated issue or PR submission. Read contribution guidelines and templates before proposing a contribution; GitHub recognizes guidelines in `.github`, the repository root, and `docs`. [Contributor guidelines](https://docs.github.com/en/communities/setting-up-your-project-for-healthy-contributions/setting-guidelines-for-repository-contributors)

To serve smaller projects, ranking should balance maintainer requests, demonstrated failures, downstream usefulness, waiting time, and feasibility within donated resources. Cap each project's share and reserve capacity for small or first-time enrolled projects. Let contributors select ecosystems or projects. Publish ranking factors and outcomes; stars and raw token consumption should not determine priority or credit.

## Issue inventories and task preparation

`issues` separates issue enumeration from task preparation and model review. Explicit repository arguments, saved groups and exclusions use a separate `--repo-limit`, defaulting to 20. The default inventory selects up to 20 open issues per repository. `--state` selects open, closed or all; repeated labels are an AND filter, and repeated issue numbers provide targeted selection.

Repository issue pagination excludes PR records and can enumerate beyond the search API's 1,000-result cap. `--all` requests additional pages, bounded by `--max-pages` up to 100 per repository per run. The manifest reports coverage, truncation and a resume cursor. A page cap, rate limit or interrupted request is partial coverage; it does not establish that all matching issues were seen. GitHub's live paginated list is not a transactional point-in-time snapshot.

A separate SQLite catalog under the selected state directory checkpoints each page and records normalized issue inventory. Resume applies saved matching filters and the next cursor; manual page/offset cursors are available. Per-page checkpoints keep completed work available after a later failure. `--from-cache` considers all matching stored records, without applying the live enumeration limit. New cached task preparation re-fetches current issue state/labels and skips records that no longer match; source/comments can still require HTTP requests.

`--prepare` produces immutable task JSON; `--enqueue` implies preparation and uses the existing queue. `--max-tasks` defaults to a global batch of 20 new or reusable tasks not already enqueued. Issue bodies are bounded, and preparation includes at most three comments by default, configurable up to five. Explicit source/test paths can supplement context. Truncation and incomplete discussion coverage remain part of the task rather than silently implying full review.

The catalog maps the stable logical repository/issue identity to its prior prepared task. Repeated host-preparation batches skip existing prepared work, while enqueue batches can reuse prepared tasks not yet enqueued. Updated comments do not automatically generate another model job. Reused tasks retain their original context. `--refresh` explicitly regenerates issue context and pins source again; existing queued snapshots remain immutable. Task content hashes identify the concrete context/source revision, while the logical mapping controls reuse across scans.

Preparation failures are recorded separately and skipped in subsequent batches, allowing later issues to advance. A deliberate `--refresh --issue N` preparation retries a selected failure and can also regenerate existing prepared work. This preparation ledger is separate from inference failure states and the worker's spending reservations.

`--out` chooses a scan manifest. A dry run can read evidence but saves no manifest/tasks and updates neither catalog nor queue. Enumeration and preparation make no model calls or budget reservations. Configured workers later use normal weekly admission and accounting; host-agent review remains outside that ledger.

An issue may be a question, feature request, duplicate, blocked report or already-addressed problem. The CLI does not automatically verify every related PR or upstream dependency, and listing an issue does not prove a fix is needed. Host-agent triage checks current related work before implementation/publication. Insufficient evidence warrants an empty diff with a clear gap. The native CLI applies no patches, executes no project tests and posts no PRs; an authorized host-agent implementation can run actual project checks separately.

## Dependency-upgrade planning

`upgrade-libs` and its `upgrade-deps` alias prepare the `dependency-upgrade` campaign. Bounded selection prioritizes manifests and lockfiles over documentation. Static inventory recognizes Python project/build/optional dependencies, simple requirements and setup.cfg entries, Node dependency scopes, and Unity project manifest dependencies. It records declarations without evaluating environment markers or executing setup.py. Dynamic declarations, includes, direct URLs, npm aliases/workspace references and unsupported syntax require further investigation; no nested source or registry URL from a manifest is followed. [Python project metadata](https://packaging.python.org/en/latest/specifications/pyproject-toml/), [dependency specifiers](https://packaging.python.org/en/latest/specifications/dependency-specifiers/), [requirements syntax](https://pip.pypa.io/en/stable/reference/requirements-file-format/)

Public release metadata is checked by default for supported Python/npm declarations. Fixed-host, unauthenticated requests have response/time limits and no automatic redirects or retries. A campaign admits at most 20 unique lookups by default, configurable up to 100 across all selected repositories; cached successes and failures share that allowance. PyPI's latest project metadata and npm's latest tag supply candidates with provenance and runtime metadata. Supported plain stable numeric versions are accepted; prereleases, unsupported versions, yanked PyPI releases and deprecated npm candidates are not guessed into alternatives. Unity package/Editor targets are not automatically verified. [PyPI JSON API](https://docs.pypi.org/api/json/), [npm registry API](https://github.com/npm/registry/blob/main/docs/REGISTRY-API.md)

Candidates do not establish that a declared range permits an upgrade, that runtime/API compatibility is preserved, or that dependent code works. Compact inventory and release evidence enter bounded task hints before recomputing task identity. Missing evidence, limits and lookup failures remain explicit. Reviewers must use recorded candidates and return an empty diff when evidence is insufficient. Default objectives preserve existing major versions and the minimum Python version; `--allow-major` requests migration analysis, while `--python` adds a Python target.

Planning requires no inference configuration. `--dry-run` reads sources and optional registries but saves no tasks or queue entries, even with `--enqueue`. `--offline` disables registry lookups; GitHub source reads still require a connection. Normal planning saves bundles and optionally queues snapshots. Models and their budgets are used when a configured review/worker runs. Planning neither installs dependencies nor regenerates lockfiles or modifies target repositories. Correct upgrades require the project's manager, baseline and regression tests, and downstream CI/build evidence in a later validation stage.

## Budget contract

The local policy uses weeks starting Monday at 00:00 UTC. It atomically reserves tokens, estimated USD, and one job before dispatch, then reconciles reported usage, including known usage on unsuccessful responses. Active reservations count against admission so concurrent processes sharing the same database cannot each spend the same remaining allowance. An ambiguous response charges the full reservation; a process crash leaves a pending reservation, which also counts against the current week until settled. Unknown outcomes require review rather than an automatic inference retry.

Token counts, model prices, and output controls vary by provider. Display the estimation method and price configuration; a local ledger is not a provider billing meter. A cap applies only to work admitted through that ledger. Separate database copies, manually run agents, and unrelated account activity cannot be governed by it. USD controls require current configured prices and conservative reservations, including reasoning usage where billed.

A percentage of a user-entered weekly allowance can become a local policy, but it is not a measured percentage of an opaque subscription quota. Do not silently switch providers, accounts, or paid credit balances after a limit. External-agent exports require the user to manage that application's limits; importing a result can record declared usage but cannot retroactively constrain it.

## Supported subscription integration: future work

OpenAI documents an optional Sign in with ChatGPT capability for open source and locally hosted apps to request consent for eligible Responses API calls using a user's plan. This provides a supported integration path; it does not establish that a remotely hosted community service has the same eligibility. A future adapter should use the documented OAuth flow and stable host identity. [Official OpenAI overview](https://developers.openai.com/siwc/token-sharing-open-source)

Keep registrations and credentials separate, refresh safely, support revocation, and link to ChatGPT usage settings for provider-managed app limits. Verify available percentage controls and eligibility in the user's account. Do not equate provider limit periods to the CLI's Monday UTC week or invent a programmatic percentage setter. [Accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)

The documented preview requires streaming and `store: false`, and does not accept `max_output_tokens`. Therefore a subscription adapter must never promise a local hard token ceiling for an in-flight request. Provider-managed limits and admission between requests are distinct controls; cancellation alone does not prove zero further consumption. [Preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)

## Validation workers: future work

Run repository code only in disposable, resource-limited sandboxes with no volunteer home directory, host socket, or account credentials mounted. Separate dependency acquisition from execution, restrict network access, and enforce time, disk, memory, and process limits. Repository configuration is input to policy, not permission to execute arbitrary host commands.

| Campaign | Required acceptance evidence |
| --- | --- |
| Bug fix | A reproducible failure at the pinned base, a regression test passing after the patch, and relevant existing tests |
| Dependency upgrade | Recorded declared/resolved versions, justified runtime and API compatibility, lockfiles regenerated by the established manager, and regression/downstream CI/build checks |
| Python compatibility/wheels | Exact interpreter, ABI, OS, architecture, package version, build logs, and tests against the installed wheel |
| Performance | Repeatable before/after benchmark on the same environment, variance, correctness checks, and stated tradeoffs |
| Unity upgrade | Exact old/new Editors and packages, import and compilation logs, relevant Edit/Play Mode tests, target-platform builds, and manual checks for visual behavior |

Python wheel checks must consider generic Python wheels, stable ABI wheels, platform tags, `Requires-Python`, and yanked files. Absence of a filename containing `cp315` is insufficient. Current cibuildwheel includes Python 3.15 targets and can run tests against installed wheels; keep targets configurable. [Compatibility tags](https://packaging.python.org/en/latest/specifications/platform-compatibility-tags/), [cibuildwheel](https://cibuildwheel.pypa.io/en/stable/)

Unity workers need suitable Editor installations and license arrangements. Upgrade sequentially across major versions and check third-party assets, shaders, packages, and platform behavior. A version-file edit alone cannot establish success. Batch API updates require the documented flags, and headless operation remains subject to Unity's terms. [Upgrade procedure](https://docs.unity.com/en-us/engine/6000.7/manual/upgrade-guides/upgrade-project), [Editor CLI](https://docs.unity.com/en-us/engine/6000.6/manual/unity-editor/command-line-arguments/editor)

## Shared coordination: future work

The current queue is local to a state directory; it is not a volunteer coordinator. A future service should deduplicate using repository identity, base commit, campaign, target, and environment specification. Lease tasks atomically with an expiry, heartbeat, and monotonically increasing fencing token. Expiring a shared scheduling lease must not release uncertain spending reservations or automatically replay an in-flight inference. Accept submissions idempotently and reject stale lease holders. Check existing work and upstream changes before any submission; expire or rebase obsolete tasks deliberately.

Treat volunteer results as claims until reproduced by a trusted validator. Keep signed or authenticated provenance, artifact hashes, and access-controlled logs; signatures identify the submitter and do not prove correctness. Bound result sizes, retries, and coordinator traffic. Credits should reflect useful accepted evidence and maintainer outcomes, with no reward for generating more PRs.

A future publisher should use a separately authorized GitHub App with narrow permissions. Enforce repository consent, per-repository PR caps, cancellation, duplicate detection, and human approval before publication. Maintainers retain merge and release authority. Publishing wheels to a package index is a separate maintainer-controlled release step.

## Delivery sequence

1. Establish a usable local CLI and persistent worker: demo, diagnostics, configuration updates, repository groups, dependency campaigns with bounded release evidence, task exchange, bounded batches and budgets; test admission, recovery and failure behavior without paid inference.
2. Pilot one Python compatibility campaign on enrolled repositories with sandbox builds and reproducible evidence.
3. Add the supported subscription adapter with explicit provider controls and cancellation behavior; preserve API-key and local-model routes.
4. Add shared enrollment, fair scheduling, leases, and independent validation; then add authorized draft PR publication.
5. Expand to performance work and Unity workers after the acceptance process is reliable.

Measure validated fixes, accepted contributions, maintainer review effort, useful work per donated budget, and project diversity. A public network is ready when it can demonstrate those outcomes while respecting contributor limits and maintainer preferences.
