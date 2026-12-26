# Contributing

Start with the demo, repository groups and upgrade-planning recipes in [README.md](README.md), then follow its local worker recipe. [ARCHITECTURE.md](ARCHITECTURE.md) describes the community-service design; [INTEGRATIONS.md](INTEGRATIONS.md) covers external agents and links their official documentation. Workers prepare local proposals. Only the trusted [coordinator](PUBLICATION.md) can submit a reviewed candidate with explicit authorization. Use a simulated GitHub transport in tests, including for interrupted submissions and maintainer revocation.

Use Python 3.13 or newer and run:

```powershell
python -m unittest discover -s tests -v
```

Tests must use temporary state and simulated inference transports. Loopback HTTP fixtures are allowed; running the suite must not spend a contributor's budget. Keep real model/provider and GitHub checks explicit. Regression tests are needed for changes to accounting, task/result parsing, claim ownership and recovery.

## Keep the first-run experience clear

Preserve the demo's ability to run without configuration, accounts or network access. It should create inspectable artifacts and distinguish snapshot checks from executed tests. Initialization must refuse to overwrite policy; `configure` should change requested settings while preserving the rest.

Repository selection, planning and external task exchange must remain usable before initialization. Use default source limits when no policy exists, and make that choice visible. OSS Sweep's own runtime uses the standard library; selected repositories have their own dependency and build environments. Do not install project dependencies as part of selection or planning.

Use readable summaries by default and `--json` for scripts. Errors should explain what happened and give a concrete next action. Show artifact paths, context omissions and budget estimates. Avoid requiring manual configuration edits when an existing command can express the choice.

Diagnostics must not run inference. Ollama diagnostics may read the loopback installed-model endpoint; OpenAI readiness checks inspect local key/rate setup without a paid request. Never print credentials.

## Repository selection and dependency campaigns

Preserve names/URL normalization, group deduplication and bounded imports in the shareable repository registry. Selection combines explicit repositories and requested groups, or uses the saved list when neither is specified. Apply exclusions and reject selections above the explicit limit rather than silently dropping repositories. Keep per-repository failures visible. Test that imports and updates preserve unrelated groups and that credentials never enter registry files.

Dependency planning should prioritize relevant manifests and lockfiles within source limits. Parse declarations as data: never execute setup.py, run install scripts, follow requirements includes or resolve project-supplied URLs during inventory. Unsupported dynamic declarations, npm aliases/workspaces and Unity package targets need explicit notes. Registry metadata is a candidate, not a compatible resolved upgrade; preserve major versions and the minimum Python version unless migration is authorized. Without sufficient version evidence, request an empty diff and explain the gap.

Keep public metadata requests fixed to supported registry hosts, unauthenticated, bounded and free of automatic redirects/retries. Share lookup limits and caching across an entire campaign. Tests must cover failed lookups, malformed versions, missing evidence and bounded hints without contacting live registries. An upgrade dry run must save no task or queue entry, even with `--enqueue`; `--offline` skips registries while source reads remain GitHub operations.

Suggested dependency changes need the target project's package manager, regenerated lockfiles and regression/downstream CI/build evidence before use. Planning must not write target source, regenerate lockfiles or imply that validation ran. External-agent integrations use CLI JSON and file exchange; do not describe that interface as an MCP server or imply that host-agent usage enters the worker's ledger.

## Preserve contributor control

For [fleet pilot](FLEET.md) changes, test stable assignments after inventory reordering and worker additions. Check source hashes and size limits on every cache hit. Exercise crash recovery, provider cooldowns and budget resets with simulated clocks and transports. Use temporary Git commits for review tests. Reject evidence from another revision, an identical reviewer and author, or missing platform runs. Race concurrent reservations against the same coordinator and test the UTC date boundary.

Keep provider credentials local. Treat repository files, campaign descriptions and model output as untrusted data. New adapters must preserve usage on failed responses, account conservatively for ambiguous outcomes and avoid silent billing fallbacks.

Queue snapshots are immutable. Claims must be atomic, and only the current owner may finish them. Running tasks never expire into automatic replay. Keep manual requeue for confirmed pre-inference blocks or interruptions. Preserve the supervisor's bounded retry policy for explicit HTTP 429 refusals and its separate charge for each attempt. Changes to batch or watch behavior must retain explicit work and time bounds.

For ecosystem campaigns, define the exact environment and acceptance evidence. A generated diff, version-file change or wheel filename alone is insufficient evidence of a working fix. Keep tests/builds/benchmarks marked `not_run` until an actual validation worker records evidence. Record failures and uncertainty so maintainers can assess a proposal quickly.

Before submitting contributions to another project, follow its contribution policy, check for existing work and obtain the authorization required for automated submissions. Shared scheduling should prioritize maintainer demand and useful validated outcomes, with capacity for smaller projects.

## Receiving agent-assisted pull requests

Use the [OSS Sweep skill](skills/oss-sweep/SKILL.md) and its [pull-request workflow](skills/oss-sweep/references/pull-requests.md) as the source of truth for agent-assisted triage, implementation and review. The [PR template](.github/pull_request_template.md) keeps the resulting handoff short and assessable.

Start with evidence and duplicates: check the current branch, issues, open PRs, recent merges and owning upstream repositories. Prefer one cohesive change to a competing fix or unrelated cleanup. Classify work as actionable, already addressed, blocked or needing human input; issue, PR and test counts are not contribution targets.

Describe the concrete failure and public before/after behavior. Record exact validation commands, environment, tested revision and observed results, with unrun checks clearly labeled. Prefer a meaningful regression through supported behavior, reuse existing fixtures and avoid tests that mirror implementation details or add maintenance without protecting distinct behavior.

For upstream dependencies, link the owning issue/PR, required commit or release and affected consumers. Use existing labels and draft/dependent conventions when applicable. Recheck blockers before costly validation or publication; an upstream patch is not evidence that its required release is available and tested.

State author/reviewer/tool provenance and review limitations without exposing private conversations. Resolve review objections with reproducible evidence before escalating unresolved tradeoffs. Do not approve a batch merely because its changes look plausible or its agents agree.

For physics, simulation or scientific-model changes, separate software correctness from domain validity. State assumptions, units and evidence, identify the domain-expert judgment still needed, and use cheap validation scaffolding while upstream models or interfaces remain unsettled.

The pilot gate checks supplied review and validation records before reserving a local slot. It cannot authenticate a reviewer's identity or the contents of an external test log. Maintainers retain merge and release decisions. A scoped user-authorized PR can proceed under the repository's contribution policy without adding a second publication confirmation.
