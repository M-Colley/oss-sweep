# Publish one reviewed change from a trusted host

Use a single coordinator machine and one local state directory for the entire fleet. Workers return commits, measurements and review artifacts. They receive no write credential. Keep the GitHub publishing account, plan, configuration and ledger under the operator's control. Run from a trusted OSS Sweep checkout outside the target working tree. Supply `GH_TOKEN` or `GITHUB_TOKEN` to the coordinator process through the operator's credential manager.

## Establish permission

Read the project's rules and its owner's defaults. Confirm that the maintainer wants the service. An independent owner, member or collaborator must supply a standalone GitHub issue comment in this format. Replace the repository and expiry.

```text
OSS Sweep consent v1 OWNER/REPO sweep-publication 2027-01-31T23:59:59Z
```

The coordinator checks the exact URL, author ID, role, repository, scope and UTC expiry. The comment grants project-level permission to propose changes. The operator must also verify the specific issue and the project's publication policy. Home uses a separate `volunteer-proposals` grant.

```sh
python -m oss_sweep --state-dir STATE gate authorize https://github.com/OWNER/REPO --consent "https://github.com/OWNER/REPO/issues/1#issuecomment-123" --limit 3 --max-open 3
```

New authorizations default to three new PRs per project per UTC day and three outstanding PRs. Existing limits remain in place. Both options accept 1 through 10. Apply lower upstream limits. If the project requests a stop, run `python -m oss_sweep --state-dir STATE gate pause https://github.com/OWNER/REPO`. It revokes that comment locally. A new authorization requires a different comment. An edit or deletion that invalidates consent also blocks publication at the next check.

For a shared pause, set `OSS_SWEEP_POLICY_FILE` to the absolute path of a UTF-8 JSON file on each trusted host. Keep one operator-managed version available to Home and Sweep. Replace it atomically. Use a simple owner wildcard or an exact project.

```json
{"exclude":["example-owner/*","another-owner/project"]}
```

A missing or invalid configured file stops work. An unset variable adds no exclusions. Repository selection and publication read this list. Publication additionally checks `[repositories].exclude` and `[issues].exclude` from OSS Sweep configuration. Review permissions before spending on inference.

## Inspect the repository list

Initialize a dedicated operator configuration with `python -m oss_sweep init` once. Preserve existing settings. Point all commands at the same trusted configuration and state directory. Keep both outside upstream checkouts. Run the following to inspect grants, pauses and exclusions. Use `--json` for the complete list.

```sh
python -m oss_sweep --json --state-dir STATE gate permissions --verify
```

Only `verified` indicates a successful current permission check. Check the scope and remaining policy conditions for each action. A past merge or approved review grants no standing permission. An unavailable GitHub check leaves the record unverified. Missing configuration blocks live consent checks, authorization and publication.

## Start with an issue for an agent discovery

Reproduce the problem independently on the same base. Follow the maintainer's chosen channel and template. Search issues, comments, related PRs and previous fixes. Reuse a matching issue, including a declined report. Keep sensitive problems private. Respect restrictions on AI use and human authorship. Stop if publication is unwelcome or the generated format cannot meet the project's requirements.

Use the same comment format as above with one scope per comment. Supply the corresponding `--scope` to `gate authorize`. Permission changes require a fresh comment. A pause revokes all local scopes.

| Scope | Allowed work |
| --- | --- |
| `sweep-issues` | File an approved report. A separate PR grant and a maintainer invitation are needed for a fix to that report. |
| `sweep-publication` | Propose reviewed PRs against confirmed demand. This is the default PR grant. It can coexist with issue-only permission. |
| `sweep-auto-fixes` | File a report and propose a reviewed fix without a further reply while the conditions below hold. This replaces overlapping grants. A narrower grant replaces automatic fixes. |

```sh
python -m oss_sweep --state-dir STATE gate authorize https://github.com/OWNER/REPO --consent COMMENT_URL --scope sweep-issues
python -m oss_sweep --json --state-dir STATE gate issue --template > report.json
python -m oss_sweep --json --state-dir STATE gate issue --report report.json --offline
python -m oss_sweep --json --state-dir STATE gate issue --report report.json
```

Fill the UTF-8 form before preview. Use the canonical project URL, affected commit, title, impact, ordered steps, expected behavior and observed result. The public body starts with `An AI agent found this bug.` Record distinct reporter and reviewer IDs, policy sources, a UTC check time within 24 hours, independent reproduction, duplicate review, public safety and human approval. These attestations require human judgment. Only the title and rendered report are sent.

After human authorization, append `--submit` to the live preview command to [create one GitHub issue](https://docs.github.com/en/rest/issues/issues#create-an-issue). A title search supplements the manual duplicate check. The coordinator counts the account's open and closed issues created on the project today and allows one new report per UTC day. Keep the returned issue URL. Repeating the same report returns the receipt. An interrupted write blocks both issues and PRs. Use `gate reconcile-issue URL` to look for an exact match. An operator who has verified the report never appeared may clear the hold after ten minutes with `--confirm-absent REPORT_SHA256`. Investigate edits, transfers and deleted issues first.

After issue-only filing, wait for a maintainer to request the change. Do not send reminders. For the automatic exception, use the filed issue URL as `demand_url`. The coordinator requires the original automatic grant, publisher, verified repository, base commit and unchanged issue content. The issue must still be open with no new discussion. A feature requires separate design agreement. Specific maintainer instructions override this exception. The coordinator adds the disclosure and link to the PR for its own reports. Set `agent_discovered` to true for other agent discoveries. Leave the automatic disclosure out of `approved_body`.

## Independent verification before publication

Run `gate audit` on the coordinator with a configured reviewer. It sends a new request with just the review instructions, objective, selected source, issue facts, revision identity and diff. It excludes prior chat, author hints, issue replies and the author's test conclusions. The coordinator checks the latest unedited approval against its own ledger. A subsequent audit invalidates the previous approval for the same patch across task refreshes. An external review file can support a local draft.

Collect [clean test receipts](CLEAN_RUN.md) on disposable Windows and Linux test hosts. Embed each receipt as `runs.<platform>.clean_receipt` before `gate check`. Both platforms must use the same test recipe and fixture hashes. The local draft can show `clean_runs_verified: false`. Publication requires both records and the approval. Inspect the raw logs and host provenance. A process environment cannot prove a remote model’s internal state or the honesty of a worker.

## Prepare a candidate

1. Reproduce the user impact. Identify a public, open issue from another user or a maintainer's explicit invitation. A linked maintainer comment must say exactly `OSS Sweep request v1 OWNER/REPO#42` with the target project and issue number. Use the issue URL for another user's report. Self-reported issues require the invitation unless the automatic exception above applies. A newer discussion invalidates a prior policy check. Establish assignment, demand, scope and permitted AI assistance. Check duplicate work and read the complete discussion. Respect projects requiring human-written messages.
2. Follow [the fleet procedure](FLEET.md) to create the task, pin the base and head commits, run the independent review and prepare evidence. A public API or design change also requires verified agreement. For a [performance change](PERFORMANCE.md), keep the raw measurements and the exact fixture.
3. Run `gate prepare` to obtain `publication.example.json` next to the evidence forms. Copy it to `plan.json` outside the upstream checkout. Preserve the generated identity. Let the trusted operator complete the fields below after inspecting the exact patch and evidence.
4. Stage the reviewed commit on the authorized source branch using your established Git workflow. The publisher expects the same repository name under the publishing account, or an account-owned target project. Only the operator can stage changes. The command never pushes, merges or edits a PR.

| Plan field | What the operator records |
| --- | --- |
| `verification_sha256` | Run `gate check` with the task, checkout, head, review and evidence. Inspect the results, then copy this digest from its JSON output. Any change to the review or evidence, including new measurements, requires a fresh check and approval. |
| `demand_url` and `impact` | The same project's issue URL or maintainer comment and the observed user impact. A project permission comment alone is insufficient. |
| `project_policy` and `owner_policy` | Sources, decisions, assignment and disclosure obligations. Check both profiles even if one has no additional requirements. |
| `policy_compliant` and `independent_evidence_checked` | Set both to true after checking the policies, independent reviewer, logs and outputs. The software validates structure and references. The operator evaluates substance. |
| `checked_at` | Actual check time in UTC, for example `2026-12-26T14:00:00Z`. Refresh after any change or within 24 hours. |
| `base_branch` and `branch` | Target and staged source branch names. Both remote commit IDs must match the reviewed patch. |
| `title` and `approved_body` | Public title and final approved Markdown. Respect the project's template. For performance work insert `{{performance_table}}` exactly once so the coordinator renders the verified measurements. |

## Preview and submit

```sh
python -m oss_sweep --state-dir STATE gate publish TASK --checkout CHECKOUT --head HEAD_SHA --review REVIEW --evidence EVIDENCE --plan plan.json
```

For performance tasks, append `--input FIXTURE`. The coordinator streams this file to verify its digest. Inspect the returned local Markdown and the title and branch values in the plan. A preview makes read-only GitHub requests and reserves no capacity. A stale base or patch requires fresh evidence and review.

After explicit authorization for that submission, repeat the same command with `--submit`. It reruns the checks and attempts one [GitHub PR creation](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request). It records a durable intent before the request. A successful response records the PR number and creation day. A repeated request for the same head or patch returns the existing URL. A different change for the same issue is held for review.

The coordinator lists the publishing account's open work and its creations on the target repository for the current UTC day. It includes drafts, merged and closed PRs. Pagination failures and missing confirmed receipts block publication. A per-project process lock serializes submissions on this host. `gate reserve` is an offline planning tool. An old reservation counts conservatively against capacity and blocks resubmission of that candidate. `pr-limit` is an advisory read. Neither command authorizes a submission.

## Resume after interruption

```sh
python -m oss_sweep --state-dir STATE gate reconcile https://github.com/OWNER/REPO
```

An outstanding intent blocks further submissions for that project. Reconciliation queries the source branch across open and closed PRs. It records an unambiguous receipt after matching the author, branches and commit. It never submits a PR. If the result is uncertain, investigate the account's activity and the exact head on GitHub. An operator who has verified the PR never existed may run the command again with `--confirm-absent HEAD_SHA` after at least ten minutes. A missing API record alone cannot prove absence. A mismatched receipt needs personal investigation. Keep the project on hold until resolved.

## Operational limits

The lock and database protect calls routed through this authority. Other credentials, other state directories, direct GitHub writes and manual submissions can race the last check. Grant write access only to the coordinator. Keep the state directory on local storage and back it up. Avoid moving either branch during publication. GitHub accepts branch names when creating a PR. The coordinator checks the base and head again on the receipt. An unexpected remote change or an in-flight request at the UTC boundary requires reconciliation. An already sent request cannot be recalled.

This workflow supports public GitHub repositories with explicit grants. Other hosts retain the local drafting and review workflow. Monitor the resulting PR, CI and release outcomes with the [PR monitor](ALERTS.md).
