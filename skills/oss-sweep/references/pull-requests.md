# Preparing and reviewing pull requests

Use this reference when a maintenance task includes issue triage, patch review or PR preparation. Follow the target repository's contribution guide, PR template, AI-assistance policy, DCO/CLA requirements and required checks.

## Scope and publication

For coordinated campaigns, apply the following controls before the standalone instructions. Use one trusted publication coordinator. Verify the project's standalone consent comment with `gate authorize URL --consent COMMENT_URL --limit 3 --max-open 3`. For a bug discovered by an agent, reuse an existing report or start with an issue. Follow the reporting channel chosen by maintainers. Avoid duplicate posts, sensitive reports and projects that prohibit automation. Use `gate permissions --verify` to check the scope. Prepare a report with `--json gate issue --template` and preview it with `--json gate issue --report REPORT.json`. Include the automatic disclosure `An AI agent found this bug.` once in both the issue and the PR. Only an authorized operator can use `--submit`. A `sweep-issues` grant covers issue filing. Normally wait for a specific maintainer request before a PR. A verified `sweep-auto-fixes` grant can cover both steps for the same unchanged, open coordinator report without subsequent discussion. Always follow stricter maintainer instructions. Limit new reports to one per repository per UTC day. Use `gate reconcile-issue URL` after a timeout.

Before publication use `gate audit` on the coordinator. Keep the latest unedited approval. Manual reviews support local drafts. Run `python -m oss_sweep.clean_run` with a reviewed recipe on separate disposable Linux and Windows hosts. Require fresh processes without credentials. Attach the complete receipt under `runs.<platform>.clean_receipt` and inspect the logs. The command requires an explicit `--trusted` flag. Never run project code on the coordinator.

Complete `publication.example.json` from `gate prepare` with the verified demand, operator policy checks and approved title and body. After inspecting the output of `gate check`, copy `verification_sha256` into the plan. Run `gate publish` with the same arguments as `gate check` and add `--plan plan.json`. Inspect the preview. Only an authorized operator can repeat it with `--submit`. The coordinator checks live GitHub counts, including drafts and closed PRs. Use `gate reconcile URL` after an uncertain write. Use `gate pause URL` to revoke a grant. Local `gate reserve` and advisory `pr-limit` checks cannot authorize publication.

For performance tasks, use paired benchmarks. Require passing correctness tests on both revisions. Pass `--input FIXTURE` when publishing and include `{{performance_table}}` once in the approved body.

- An instruction to create a PR authorizes that publication within the requested scope. Complete the concrete patch and appropriate checks, then create the PR without asking for the same permission again.
- Without publication authority, prepare a local patch and PR title/body draft. Do not spontaneously publish issues, comments or PRs.
- Include upstream publication when it is covered by the user's request; otherwise prepare its local draft and explain the dependency.
- Creating labels, merging and releasing are separate actions requiring their own authority. Agent review does not replace required human approval or give merge authority.
- Standard user-authorized contributions can proceed without enrollment in a shared maintenance campaign, subject to repository policy.
- Keep private communications, credentials and unpublished discussions out of public artifacts. Ground public rationale in repository evidence.
- Keep suspected security vulnerabilities out of public issues, PRs and comments. Draft a private report for the user. Send it through the project's security policy or GitHub private vulnerability reporting only with the user's authorization. The security policy can come from the owner's `.github` repository.

## Triage before changing code

1. Review feedback on the contributor's previous pull requests with `python LAUNCHER --json pr-feedback OWNER/REPO --author LOGIN`. Follow `search.next_page` with the same limit and open shortened or unread discussions. Carry applicable maintainer requests into the work.
2. Read the contribution policy of the repository and of its owner. GitHub applies the default community health files of the owner's public `.github` repository, such as CONTRIBUTING and SECURITY, to repositories without their own. An organization's profile is `profile/README.md` in that repository and can state further rules. Record rules that gate outside work, such as assignment before a PR, labels that open an issue to outside contributors, bots that enforce those labels and AI-use rules on who writes PR descriptions.
3. Read `has_pull_requests` and `pull_request_creation_policy` from `GET /repos/{owner}/{repo}`. A `false` value for `has_pull_requests` blocks every pull request. A `collaborators_only` policy limits pull requests to accounts with write access. Confirm that the same request with the publishing account's token returns `permissions.push` as `true`. OSS Sweep copies both settings into a task hint at preparation time. Recheck them before publication.
4. Read each relevant issue and linked discussion, then check its current status against the current default branch.
5. Search open and closed PRs, including merges, with `python LAUNCHER --json pr-search OWNER/REPO "code identifier"`. Use a distinctive term from the report to find work that never references the issue. Inspect each candidate's diff and checks, issue comments and upstream dependencies before starting parallel work.
6. Establish a concrete failure or performance problem: trigger, affected versions, observed behavior and expected public behavior. Record missing reproduction evidence explicitly.
7. Choose one cohesive change that a maintainer can assess. Reuse or extend existing work where appropriate; do not publish a competing PR merely because another agent found the same problem. Group fixes to the same function or file into one PR, because parallel PRs that edit the same arguments and changelog entries conflict with each other.
8. Classify remaining work as actionable, dependent/blocked, already addressed or needing human/domain input. An issue count is not a target for bulk closing or a reason to flood a project with PRs.
9. Treat a change as a design change when it adds or changes public API, arguments, defaults, output or dependencies, or when it picks one of several plausible behaviors that the issue leaves open. Open its PR only after a maintainer has agreed on that design in the issue. A maintainer has the GitHub author association `OWNER`, `MEMBER` or `COLLABORATOR`. The agreement names or endorses the design that the PR implements, such as function names, arguments, defaults and behavior. Treat a general invitation to send a PR as an open design question. Without agreement, write no code. The user decides whether to post one concise design proposal in the issue. Before opening the PR, run `python LAUNCHER --json pr-design OWNER/REPO --issue N --agreement URL --author LOGIN` and link the agreement in the PR body.
10. When the policy requires assignment, request it on the issue only with publication authority and after the steps above. Wait for the maintainer's answer before opening a PR.

Recheck the target branch and relevant pending work before publication. A fix can become obsolete when a dependency, replacement model or related PR lands. Read the issue's new comments immediately before each comment or PR. A fix posted in a comment counts as existing work. Explain the new evidence; close or withdraw public work only when authorized.

## Labels, architectural ownership and dependencies

Read the repository's existing labels and conventions. Map the change onto that vocabulary; do not introduce a universal labeling scheme or create labels as a side effect.

| Dimension | Apply when the project uses it |
| --- | --- |
| Architectural layer | For example, task/environment behavior, simulated model/physics, or methods/training configuration |
| Affected component | Existing subsystem, model family, task or package labels |
| Work state | The project's existing dependent, blocked or ready-for-review status |

Those layer examples are conditional. Respect the project's actual boundaries rather than reorganizing it to fit them. A task's public success metrics, a model's physical assumptions and a method's optimization choices may have different owners and acceptance tests.

For dependency-related fixes:

- Identify the repository that owns the defect and map upstream work to downstream consumers. Prefer a fix at its owning layer over an unexplained downstream workaround.
- Record the upstream issue/PR, required commit or release, affected consumer and condition that removes any temporary workaround.
- Link dependent PRs and use existing dependent/blocked labels when policy and permissions allow. Distinguish “upstream patch exists” from “required release is available and tested.”
- Recheck pending models, interfaces and releases before expensive validation or rebasing. A newer upstream implementation may remove the failure or change its assumptions.
- Do not hardcode remembered PR numbers or dependency statuses into a reusable workflow; retrieve their current state.

## Keep the change and tests maintainable

Implement the smallest justified fix. Avoid unrelated refactoring, new dependencies, generic frameworks and cleanup that increases review load without addressing the problem.

Prefer one meaningful regression through a public behavior or supported interface. Where practical, show that it fails on the pinned baseline and passes with the patch. When comparing failing tests between the two revisions, include errors and failed subtests. A `unittest` test whose subtest fails still shows as `PASSED` in pytest 9.2. Match summary lines that start with `SUBFAIL`, which covers pytest's `SUBFAILED` and the older pytest-subtests plugin's `SUBFAIL`. Reuse existing fixtures and extend an existing test when that is clearer than adding another harness.

Do not mirror the implementation with brittle call-order assertions, duplicate snapshots or tests that merely repeat constants from the changed code. Add test cases for distinct behavior, not for volume. Low-impact documentation or configuration edits need appropriate checks rather than invented regression suites.

Run the relevant existing checks. Record the exact commands, environment and results. A proposed test, unexecuted command, successful text-diff check or plausible benchmark is not execution evidence.

Treat a change that turns an error into a returned result as a regression until an independent reference confirms the result. Compare reported numbers with the owning package's own functions, such as `predict()`, or with published values. When the correct result is unknown, prefer an informative error or a documentation fix.

## Independent review before maintainer escalation

Give a separate reviewer the problem, base/head revisions, patch and actual validation evidence. Prefer a different model when available within the authorized budget. If only self-review, the same agent or another run of the same model was available, state that limitation; do not claim independent cross-model review.

The reviewer should check:

- Whether the failure is real and the change addresses it without expanding scope.
- Public behavior, compatibility, dependency assumptions and omitted cases.
- Whether tests exercise the problem and remain understandable to maintainers.
- Whether reported checks actually ran against the submitted head.
- Whether reported numbers match an independent reference, such as the owning package's estimates or predictions.
- Whether each closing keyword matches what the PR resolves.
- Whether a linked maintainer agreement endorses the design that the patch implements.
- Whether an upstream or pending change makes the patch unnecessary.

The author and reviewer should first resolve disagreements using a reproducer, failing/passing tests, code references, logs or authoritative project documentation. The author fixes the issue or provides a concrete rebuttal, and the reviewer verifies it. Do not turn two agreeing agents into a correctness guarantee.

Escalate unresolved tradeoffs with a short statement of the competing claims, supporting evidence and decision needed. Stop at the budget boundary and record unfinished review. Do not auto-approve a collection of reasonable-looking PRs; humans retain the project's merge and release decisions.

## Revisions, conflicts and follow-up

Use this section after publication, when a revision, merge conflict, failing check or review comment needs action.

- Push worker revisions to a separate review branch. After review, fast-forward the PR branch only when the current PR head and the current base are both ancestors of the reviewed commit. This preserves commits that maintainers pushed to the PR branch.
- Treat a merge-conflict resolution as a new patch. Parse or build every file the resolution touched and rerun the affected tests before pushing. Maintainers can merge a refreshed head before its CI finishes.
- Update the PR body after each revision so that versions, function names and described behavior match the new head.
- Repositories that require a version bump or changelog entry in every PR produce a conflict in every open PR after each merge. Keep fewer PRs open there and refresh them in merge order.
- Classify each failing check against the current base branch before changing code. A lint job that checks whole touched files can flag lines the PR did not add. A test that fails only in the full suite can depend on state that another test file leaks; run that file alone on the base and patched revisions. Keep pre-existing failures out of the patch and record their evidence.
- Regenerate platform-specific snapshots on a matching platform. Copy a regenerated snapshot to another platform variant only when both variants were byte-identical on the base revision, and let CI confirm it.
- List authored PRs through the GraphQL `viewer.pullRequests` connection, which the OSS Sweep monitor uses, or read known PR URLs directly. The search index can omit existing PRs.
- Parallel agent sessions can share one GitHub account. Before opening a PR, list the repository's open PRs from that account. Before replying, check the thread for an existing reply from the same account.
- Answer each unanswered maintainer comment once, after pushing the requested change, and cite the commit. Skip replies to bare approvals and automated overviews. Verify automated review suggestions before applying them.

## Simulation, physics and model changes

Distinguish software correctness from scientific plausibility. Changes to physical models, constitutive assumptions, contact behavior, calibration or simulated anatomy need relevant domain expertise as well as code review.

State assumptions, units, parameter sources, supported regimes and known limitations. Identify suitable empirical comparisons, such as observed trajectories, marker positions or measured signals when relevant. Record dataset provenance, preprocessing, evaluation conditions and uncertainty; numerical stability or a passing unit test alone does not validate a physical model.

When upstream models or interfaces are unsettled, prepare cheap scaffolding now: data adapters, unit conversions, small fixtures, evaluation interfaces and documented protocols. Mark the dependency explicitly and defer costly training, large simulations or broad empirical runs until the required versions and assumptions are ready. Ask for expert judgment on unresolved scientific choices rather than inventing it.

## PR description and final handoff

Lead with the concrete problem and resulting behavior. Follow the repository template; otherwise use a short structure such as:

```text
Problem and behavior: trigger; before/after example; affected versions.
Change: the minimal fix and any necessary compatibility tradeoff.
Validation: exact commands, environments, results and unrun checks.
Dependencies: upstream links, required revision/release, existing labels/status.
Review: reviewer/tool provenance, what was checked and remaining limitations.
Human decisions: unresolved assumptions, blocked validation or approval items.
```

Write `Closes #N` only when the PR resolves every request in the issue thread. Otherwise write `Part of #N` and state what remains. A regression test can close an issue that already works on the default branch when the test checks the reported values, labels or messages and fails if the problem returns. When an issue needs changes in two repositories, put `Closes` in one PR only, write `Part of` in the other, and say in both bodies that the issue is fixed when both merge.

Use plain technical prose, with no promotional claims about agents or inflated certainty. Follow the project's disclosure policy factually and briefly. When the policy requires the developer to write the PR description, leave the description to the user. Give the user the verified facts: problem, change, commands, results and links. Reviewer provenance should describe the review that actually happened, including whether a different model was available; do not expose private conversation details.

Publish an authorized PR after a concrete patch and appropriate checks are available, or its validation limitations are clearly stated. Follow the user's requested PR state and repository convention; use draft/dependent status for blocked work. Include enough evidence for focused human review. Before handoff, confirm that the diff, description, dependency status and reported validation match the latest submitted head.

Query CI once after each push and report pending runs without polling loops, timers or background watchers. Before attributing a failure to the patch, compare the failing job with the latest base-branch run and with unrelated open PRs. Link the open PR that fixes a base-branch failure.
