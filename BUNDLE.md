# Offline task bundles

`bundle` prepares an OSS Sweep task from exact files in an existing, trusted local Git checkout or bare mirror. Provide a full 40-character commit SHA and the canonical HTTPS URL. The command accepts `github.com`, `gitlab.com`, and `codeberg.org` URLs with a single owner and project segment. The host and repository are part of the task identity.

```sh
python -m oss_sweep bundle https://codeberg.org/example/project --checkout ./mirrors/project.git --commit "$PINNED_SHA" --objective "Fix rounding at the supported boundary" --file src/rounding.py --file tests/test_rounding.py --out ./bundle.json
python -m oss_sweep export-task ./bundle.json
```

Set `PINNED_SHA` to the full commit SHA before running the example. In PowerShell, set the `$PINNED_SHA` variable. With the default output location, the command prints the task path under the configured state directory. Use `--kind` and `--target` for a campaign with a specific target version.

The command opens the local object database with read-only Git commands. It disables Git transports, lazy fetching, and replacement refs. It reads only the explicit regular UTF-8 files at the pinned commit. Configured file and context limits apply. The task records the original blob hashes and `not_run` validation status. Uncommitted content and working tree filters have no effect.

Use a trusted Git executable with `--no-lazy-fetch` support and a repository stored on a local filesystem. The supplied URL identifies the claimed host. The operator verifies repository visibility and whether the host serves the commit. The task requires a SHA-1 repository and a flat `owner/project` identifier. Owner names use ASCII alphanumerics and hyphens. A missing requested object causes an error. Submodule contents and Git LFS payloads require separate retrieval. A committed Git LFS pointer is ordinary text.

Bundling runs fully offline and saves a local task file. Use `export-task` with the emitted task path for a manual proposal workflow. The existing issue discovery and monitoring commands support GitHub.
