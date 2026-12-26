# Run a maintenance pilot across PCs

Start with one maintainer-approved project, one author agent and a fresh reviewer. Use separate Linux and Windows validation environments. Assign one PC to record submission slots for the whole campaign. The same PC can also run a worker. Expand the inventory after you have measured the first few contributions.

## Rehearse without a provider

From an OSS Sweep checkout with Python 3.13 or newer and Git on the path, run these offline checks.

```sh
python -m unittest discover -s tests -p test_fleet.py -v
python -m unittest discover -s tests -p test_supervisor.py -v
python -m unittest discover -s tests -p test_gate.py -v
```

The fixtures assign 2,500 synthetic repositories to 10 and 20 workers, simulate budget resets and process interruptions, and review real local Git commits with mocked inference. A concurrency test lets 20 callers compete for seven available slots. The test suite supplies synthetic platform evidence. Real submissions need logs from both systems.

Run `python scripts/benchmark-pilot.py --repeats 3` to measure planning with 5,000 synthetic repositories, cache reuse and prompt serialization. The script checks assignment stability and prompt equivalence. It reports elapsed time, traced Python allocations, simulated fetch counts and UTF-8 bytes. Measure provider tokens, operating system memory, network traffic and reviewer effort separately during a real pilot.

## 1. Partition the inventory once

Keep a private inventory of GitHub repositories, one `owner/name` per line. Save the source list and the assignment version. Run this on the coordinator with a new output directory.

```sh
python -m oss_sweep fleet inventory.txt --workers 10 --batch-size 20 --out plan-01
python -m oss_sweep --repos-file plan-01/pc-01-batch-0001.json repos list
```

Use an emitted filename that exists in your plan. Copy each PC's JSON batches to that worker. The planner accepts up to 50,000 unique repositories in 4 MiB. It normalizes names and assigns each repository to one numbered PC using rendezvous hashing. When a PC joins, only repositories assigned to the new PC move. Before changing assignments, stop dispatch for affected repositories and reconcile existing jobs. Each PC has a local queue. The plan provides no remote locking or automatic job transfer.

Keep each worker's configuration, state and Git credentials local. Run commands from a trusted OSS Sweep directory. Set `--state-dir` and `--config` consistently if you change their defaults. Split the total token, job and cost allowances across workers. Each ledger enforces its own allocation.

## 2. Spend inference on reproducible problems

Read a small inventory before allocating a model job. The first command reads up to five open issues per repository. The second pins one selected issue and its relevant source. Replace the example project, number and paths with values from your inventory.

```sh
python -m oss_sweep --repos-file plan-01/pc-01-batch-0001.json issues --limit 5
python -m oss_sweep issues OWNER/REPO --issue 42 --prepare --comments 1 --file src/mean.py --file tests/test_mean.py
```

For a model-discovered candidate, ask the author to identify one observable failure, a minimal input and its expected result. Reproduce that behavior against the current base and check related issues, open PRs, recent merges and upstream dependencies. Drop duplicates and unsupported guesses. Use a focused task for the remaining candidate.

```sh
python -m oss_sweep prepare OWNER/REPO --kind bugfix --objective "Preserve the fractional mean of [1, 2]. Expected 1.5." --file src/mean.py --file tests/test_mean.py --out task.json
```

GitHub preparation reads bounded files without a full checkout. The local `source.sqlite3` cache rechecks the Git blob hash and byte limit before reuse. It retains up to 64 MiB of payload and 10,000 entries. SQLite metadata, queues and result files use additional disk space. Repository metadata stays live. For an existing checkout or bare mirror, [bundle](BUNDLE.md) reads selected files offline on GitHub, GitLab or Codeberg projects.

```sh
python -m oss_sweep bundle https://codeberg.org/OWNER/REPO --checkout ./mirror.git --commit BASE_SHA --objective "Preserve fractional means" --file src/mean.py --out task.json
```

Save one task per candidate. Substitute the actual task path printed by `issues --prepare` or `bundle` for `task.json` below. Replace `BASE_SHA` and `HEAD_SHA` with complete commit IDs.

## 3. Run a small batch

Use the current agent directly or queue a task for an explicitly configured provider. For a fresh local Ollama worker, replace `INSTALLED_MODEL` with the installed model name. Use `configure` for an existing policy.

```sh
python -m oss_sweep init --provider ollama --model INSTALLED_MODEL --weekly-tokens 100000 --weekly-usd 0 --weekly-jobs 10
python -m oss_sweep doctor
python -m oss_sweep enqueue task.json
python -m oss_sweep worker --dry-run --max-jobs 1
python -m oss_sweep supervise --max-jobs 1 --max-seconds 300 --desktop
```

Start with one serial supervisor per PC. Schedule bounded passes using [Task Scheduler or systemd](RECOVERY.md). The supervisor exits between passes. It waits out weekly limits, retries explicit HTTP 429 responses twice at most and isolates abandoned claims for review. It cannot restart an external chat session.

On a memory-constrained PC, try these settings in the existing `[limits]` table of `oss-sweep.toml` before preparing new tasks. Keep the same limits through review. Increase them when missing source prevents a reliable decision. These settings bound task content and generated output. The model runtime and build tools have their own memory requirements.

```toml
[limits]
max_files = 6
max_file_bytes = 12000
max_context_bytes = 24000
max_output_tokens = 2048
```

Keep internal handoffs short. Record the task ID, reproduction, touched paths, failing assertion and remaining uncertainty. Reuse saved task and report paths. Preserve exact commands and failure messages. Compact JSON and explicit source selection reduce repeated context. Measure actual model usage through `budget` and reserve capacity for review.

## 4. Challenge the committed patch

The author implements one focused change in an authorized checkout at the pinned base. Commit the change and regression test. Give the reviewer the problem and patch without the author's conclusion.

```sh
python -m oss_sweep gate prepare task.json --checkout ./project --head HEAD_SHA
```

This exports `review.txt`, `review.example.json` and `evidence.example.json`. Copy the forms to new files before editing them. For an external reviewer, use a fresh session and record the reviewer's distinct public ID, verdict and reason in `review.json`. Manual reviews support local drafts. For publication, request a separate inference under the configured budget.

```sh
python -m oss_sweep gate audit task.json --checkout ./project --head HEAD_SHA --dry-run
python -m oss_sweep gate audit task.json --checkout ./project --head HEAD_SHA
```

Use the printed review path in place of `review.json`. The audit caps output at 1,024 tokens or the configured maximum, whichever is lower. One model can serve both sessions. Record the actual provenance. Investigate `revise` and `abstain` decisions. A changed patch needs fresh review and evidence.

## 5. Verify both platforms and render the draft

Run the same regression against the base and patched commit in isolated Linux and Windows environments. If the test is new, supply the same test fixture to the base. Confirm the failure describes the reported behavior. A missing test module or broken setup invalidates the comparison. Run the relevant suite on the head. Keep provider credentials and personal directories out of the test environments.

Use the [clean verification runner](CLEAN_RUN.md) on both hosts.

Fill `evidence.json` with distinct before and after behavior, the change, related work, limitations and the author ID. Set `deduplicated` after checking current work. Set `change_type` to `fix` or `feature`. A feature needs `design_agreement`, the URL of the issue or issue comment where a maintainer agreed on the design. The gate rejects `fix` for an issue with a feature, enhancement, proposal, suggestion or wishlist label. For a feature it checks with `GITHUB_TOKEN` or `GH_TOKEN` that the agreement's author is an owner, member or collaborator of the repository and a different account from the token's. For each platform record the environment, exact commands, observed failure, artifact location and integer exit codes. The regression must fail on the base and pass on the head. The head suite must pass.

```sh
python -m oss_sweep gate check task.json --checkout ./project --head HEAD_SHA --review review.json --evidence evidence.json
```

The gate checks the task's source hashes against Git and binds the forms to the project, task, commits and patch digest. It checks the reported evidence structure. A trusted operator or CI system must verify the logs and identities. Write public descriptions in complete sentences. State what changed for the user and link reproducible evidence. Keep unverified or platform-specific work out of this two-platform pilot.

## 6. Preview one verified submission

Use [one trusted publication coordinator](PUBLICATION.md). Verify the project's standalone consent comment with `gate authorize URL --consent COMMENT_URL --limit 3 --max-open 3`. For a bug discovered by an agent, reuse an existing report or start with an issue. Follow the reporting channel chosen by maintainers. Avoid duplicate posts, sensitive reports and projects that prohibit automation. Use `gate permissions --verify` to check the scope. Prepare a report with `--json gate issue --template` and preview it with `--json gate issue --report REPORT.json`. Include the automatic disclosure `An AI agent found this bug.` once in both the issue and the PR. Only an authorized operator can use `--submit`. A `sweep-issues` grant covers issue filing. Normally wait for a specific maintainer request before a PR. A verified `sweep-auto-fixes` grant can cover both steps for the same unchanged, open coordinator report without subsequent discussion. Always follow stricter maintainer instructions. Limit new reports to one per repository per UTC day. Use `gate reconcile-issue URL` after a timeout.

Before publication use `gate audit` on the coordinator. Keep the latest unedited approval. Manual reviews support local drafts. Run `python -m oss_sweep.clean_run` with a reviewed recipe on separate disposable Linux and Windows hosts. Require fresh processes without credentials. Attach the complete receipt under `runs.<platform>.clean_receipt` and inspect the logs. The command requires an explicit `--trusted` flag. Never run project code on the coordinator.

Complete `publication.example.json` from `gate prepare` with the verified demand, operator policy checks and approved title and body. After inspecting the output of `gate check`, copy `verification_sha256` into the plan. Run `gate publish` with the same arguments as `gate check` and add `--plan plan.json`. Inspect the preview. Only an authorized operator can repeat it with `--submit`. The coordinator checks live GitHub counts, including drafts and closed PRs. Use `gate reconcile URL` after an uncertain write. Use `gate pause URL` to revoke a grant. Local `gate reserve` and advisory `pr-limit` checks cannot authorize publication.

For performance tasks, use [paired benchmarks](PERFORMANCE.md). Require passing correctness tests on both revisions. Pass `--input FIXTURE` when publishing and include `{{performance_table}}` once in the approved body.

## 7. Review exceptions and outcomes

```sh
python -m oss_sweep monitor --desktop --inbox PR-Inbox.html
python -m oss_sweep alerts
```

Run the [GitHub monitor](ALERTS.md) from one operator account with `gh` authenticated. Open the local HTML file to inspect active alerts. Check coverage across the scan cycle. Worker alerts stay on their originating PC.

Track accepted fixes, reopened defects, requests for revision, maintainer review time when supplied, and tokens per accepted fix. For each submission cohort, report merged, closed without merge and still open counts at the same follow-up interval. Record discarded candidates and coverage gaps separately. Compare outcomes before increasing concurrency.
