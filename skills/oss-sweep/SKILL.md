---
name: oss-sweep
description: Review selected open source repositories and GitHub issues for bugs, performance, dependency upgrades and compatibility using OSS Sweep. Use for repository selection, issue inventories and maintenance campaigns with focused fixes and pull requests supported by actual validation.
---

# OSS Sweep

Turn a scoped maintenance request into a useful, independently reviewable contribution. Reuse the user's repository choices, provider, budget and existing work. Avoid optimizing for issue counts, PR counts or test counts.

## Start with the intended mode

- **Current-agent mode is the default.** Use this agent to investigate and implement the requested change. OSS Sweep prepares context and checks proposal text; another model account or API key is not needed for that exchange.
- **Configured-worker mode** applies when the user chooses OSS Sweep's Ollama/API provider. Its local ledger reserves weekly tokens, estimated USD and jobs. Do not silently switch a host-agent request to that billing route.
- Host-agent usage follows the host's account controls. This skill cannot measure or enforce a percentage of an opaque weekly subscription quota. Respect the user's stated work/budget boundary and disclose unmeasurable usage rather than inventing accounting.

Resolve `scripts/oss_sweep.py` from this skill's directory to an absolute launcher path. It selects the installed/source CLI and a stable workspace, keeping repository lists and budgets shared across agent sessions. Use `--workspace` only when the user intentionally chooses another profile. For setup, repository selection, task preparation and result exchange, read [references/workflows.md](references/workflows.md).

Use `issues` for bounded or resumable GitHub issue inventories and issue-linked task preparation; read the issue workflow in [references/workflows.md](references/workflows.md) when that mode applies. Enumeration makes no model calls. Inspect its coverage, truncation and cursor before claiming that all matching issues were collected. Preparing a bounded task batch does not mean every enumerated issue was reviewed.

Use connected GitHub tools or `gh`, when available, for current related PRs, upstream work, full discussions and checks. The CLI does not automatically verify every related PR or upstream blocker. Reuse prepared issue tasks and existing checkouts; choose `--refresh` deliberately rather than regenerating work merely because comments changed.

For a multi-PC pilot, follow the [fleet workflow](references/workflows.md#multi-pc-pilot). Keep one owner per repository and route every reservation through one coordinator. Require a fresh reviewer and Linux and Windows evidence for each pilot candidate. Keep internal messages short by sharing task IDs, exact failures and artifact paths. Write public PRs in complete sentences with observed before and after behavior, validation and limitations.

## Investigation and implementation

Establish the affected repository, branch/version, concrete failure or performance problem, and acceptance evidence. Check the target project's contribution instructions, the defaults and profile in its owner's `.github` repository, GitHub's pull request settings and relevant existing/upstream work before creating a competing fix. Distinguish actionable work from blocked, already addressed or expert-dependent work. Keep suspected security vulnerabilities out of public artifacts and handle them as [references/pull-requests.md](references/pull-requests.md) describes.

Issue inventories also contain questions and feature requests. Triage their actual intent and current applicability; an issue number is not proof of a bug. Implement a feature or an open design choice only after a maintainer has agreed on that design in the issue, and confirm the agreement with `pr-design` before opening the PR. [references/pull-requests.md](references/pull-requests.md) defines both conditions. Keep blocked or already-covered work visible and return an empty diff with the evidence gap when a supported fix cannot be established.

Keep each change cohesive. Preserve supported behavior and runtime/platform constraints unless the requested migration changes them. Reuse the project's architecture, dependencies and test fixtures. Add a regression only when it protects a distinct behavior; avoid duplicate tests, brittle implementation assertions, new frameworks and unrelated refactoring.

For dependency upgrades, prefer `upgrade-libs` to collect pinned manifests and bounded PyPI/npm release candidates. Recorded candidates do not resolve compatibility. Do not invent versions, integrity hashes, release availability or benchmark gains. Unity/physics/model assumptions require their appropriate validation rather than a version-file edit.

Select the appropriate validation route:

- **Proposal only:** inspect the bounded task, produce the documented JSON result and import it. Report snapshot matching as text-context checking. An empty diff with a precise evidence gap is preferable to a speculative fix.
- **Requested implementation or PR:** work in an authorized checkout/worktree at a known base and run proportionate project checks in a suitable environment. The exported CLI prompt describes its proposal-only provider, not a grant or restriction replacing the user's implementation request. Record actual host-run commands/results separately; imported reports deliberately retain `not_run` for tests they did not execute.

Before a PR or maintainer handoff, use a separate reviewer when available within the authorized budget. Give it the problem, revisions, patch and observed validation; let it challenge the change without being led to the author's conclusion. Prefer a different model when available, but accurately distinguish self-review, independent same-model review and cross-model review. Resolve objections with evidence before escalating unresolved decisions to a person.

## Pull requests and upstream work

When the task includes contributions, PR review or publication, read [references/pull-requests.md](references/pull-requests.md). It covers labels, upstream sequencing, test maintenance, independent review, domain expertise, a concise PR description, and follow-up on revisions, merge conflicts, failing checks and review comments.

For new agent discoveries, default to an attributed issue before a PR. Reuse existing issues. Follow stricter project rules and wait for an invitation unless a verified automatic-fix grant covers this report. For coordinated campaigns, require verified maintainer consent, user demand, policy checks and independently checked evidence. Only the trusted coordinator may submit through `gate publish --submit` after preview. Follow [the publication procedure](references/workflows.md). Workers must never post directly.

An instruction to create a PR authorizes that scoped publication; do not ask for the same permission again. Without publication authority, finish the local change/proposal and PR draft. Follow the requested PR state and repository policy; keep blocked work visibly dependent or draft. Creating labels, merging, releasing and bulk closing issues require their own scope.

Use existing labels to explain component/layer and dependencies when permitted. Recheck pending upstream releases or replacement models before expensive validation. Do not copy private conversations, remembered PR numbers or outdated blocker states into public artifacts.

For scientific or physical-model changes, separate software correctness from plausibility. State assumptions and evidence, request relevant expert judgment on unresolved modeling choices, and prepare cheap validation scaffolding while upstream models remain unsettled.

## Finish with an assessable result

Report the concrete change, relevant issue/PR links, tests or measurements actually run, validation not performed, dependency/blocker status and reviewer provenance. Keep PR descriptions factual and short enough for a maintainer to decide what needs attention. Recheck that claims match the submitted head. Do not turn agreeing agents or a passing patch-context check into a claim of correctness.
