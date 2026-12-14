"""Prepare a commit-pinned task from an operator-supplied local Git repository."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from time import monotonic

from .github import validate_repo
from .tasks import (
    KINDS,
    campaign_hints,
    portable_path_set,
    task_id,
    validate_target,
    validate_task,
)

_HOSTS = ("github.com", "gitlab.com", "codeberg.org")
_DEADLINE_SECONDS = 30


def add_bundle_parser(commands):
    parser = commands.add_parser(
        "bundle", help="Prepare a task from an offline Git checkout"
    )
    parser.add_argument(
        "repository_url", help="Canonical HTTPS URL on GitHub, GitLab or Codeberg"
    )
    parser.add_argument(
        "--checkout", required=True, type=Path, help="Local checkout or bare mirror"
    )
    parser.add_argument("--commit", required=True, help="Full 40-character commit SHA")
    parser.add_argument("--kind", choices=KINDS, default="bugfix")
    parser.add_argument("--objective", required=True)
    parser.add_argument(
        "--file", action="append", required=True, help="Exact path at the commit"
    )
    parser.add_argument("--target", default="")
    parser.add_argument("--out", type=Path)


def _git_executable():
    name = "git.exe" if os.name == "nt" else "git"
    for directory in os.get_exec_path():
        if os.path.isabs(directory):
            if executable := shutil.which(os.path.join(directory, name)):
                return executable
    raise ValueError(
        "Git must be available from an absolute entry on the operator's PATH"
    )


def git_context(checkout: Path) -> tuple[str, dict[str, str]]:
    """Return the absolute Git executable and environment for local reads."""
    git_env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith("GIT_")
    }
    git_env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_CEILING_DIRECTORIES=str(checkout.parent),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
    )
    return _git_executable(), git_env


def prepare_bundle(
    checkout, repository_url, commit, kind, objective, target, files, limits
):
    host, _, repository = repository_url.removeprefix("https://").partition("/")
    if host not in _HOSTS or repository_url != f"https://{host}/{repository}":
        raise ValueError(
            "Use a canonical HTTPS repository URL on GitHub.com, GitLab.com or Codeberg.org"
        )
    repository = validate_repo(repository)
    if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        raise ValueError("Supply a full 40-character Git commit SHA")
    commit = commit.lower()
    if kind not in KINDS or not 1 <= len(objective.strip()) <= 4000:
        raise ValueError(
            "Supply a supported campaign kind and an objective of 1–4000 characters"
        )
    validate_target(kind, target)
    if not 1 <= len(files) <= limits["max_files"]:
        raise ValueError(
            "Supply at least one --file within the configured file count limit"
        )
    portable_path_set(files)
    checkout = checkout.absolute()
    if os.name == "nt" and checkout.drive.startswith("\\\\"):
        raise ValueError("Use a local checkout directory")
    checkout = checkout.resolve(strict=True)
    if not checkout.is_dir() or (os.name == "nt" and checkout.drive.startswith("\\\\")):
        raise ValueError("Use a local checkout directory")

    git, git_env = git_context(checkout)
    deadline = monotonic() + _DEADLINE_SECONDS

    def read_git(*arguments, failure, max_bytes=64):
        command = [
            git,
            "--no-lazy-fetch",
            "--no-replace-objects",
            "--literal-pathspecs",
            *arguments,
        ]
        with (
            ThreadPoolExecutor(max_workers=1) as reader,
            subprocess.Popen(
                command,
                cwd=checkout,
                env=git_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process,
        ):
            try:
                pending = reader.submit(process.stdout.read, max_bytes + 1)
                output = pending.result(timeout=max(0, deadline - monotonic()))
                if len(output) > max_bytes:
                    raise ValueError(
                        f"{failure}. Git output exceeded the expected size."
                    )
                if process.wait(timeout=max(0, deadline - monotonic())):
                    raise ValueError(failure)
            except (TimeoutError, subprocess.TimeoutExpired) as error:
                raise ValueError(
                    f"Local Git read exceeded {_DEADLINE_SECONDS} seconds"
                ) from error
            finally:
                if process.poll() is None:
                    process.kill()
        return output

    if (
        read_git(
            "rev-parse",
            "--show-object-format",
            failure="Cannot read the local repository with offline Git",
        ).strip()
        != b"sha1"
    ):
        raise ValueError("Task bundles require a SHA-1 repository")
    if (
        read_git(
            "cat-file", "-t", commit, failure="Commit is unavailable locally"
        ).strip()
        != b"commit"
    ):
        raise ValueError("The supplied SHA must identify a commit object")

    entries = []
    remaining = limits["max_context_bytes"]
    for path in files:
        encoded_path = path.encode("utf-8")
        listing = read_git(
            "ls-tree",
            "-l",
            "-z",
            "--full-tree",
            commit,
            "--",
            path,
            failure=f"Cannot inspect the requested path: {path}",
            max_bytes=len(encoded_path) + 128,
        )
        metadata, _, name = listing.partition(b"\t")
        columns = metadata.split()
        if name != encoded_path + b"\0" or len(columns) != 4:
            raise ValueError(f"Requested file is missing or not regular: {path}")
        mode, object_type, object_sha, size = columns
        if mode not in (b"100644", b"100755") or object_type != b"blob":
            raise ValueError(f"Requested file is missing or not regular: {path}")
        if not re.fullmatch(rb"[0-9a-f]{40}", object_sha) or not size.isdigit():
            raise ValueError(f"Requested blob is unavailable locally: {path}")
        size = int(size)
        if size > limits["max_file_bytes"] or size + len(encoded_path) > remaining:
            raise ValueError(
                f"Requested file exceeds the file or context byte limit: {path}"
            )
        blob_sha = object_sha.decode("ascii")
        raw = read_git(
            "cat-file",
            "blob",
            blob_sha,
            failure=f"Cannot read the requested blob: {path}",
            max_bytes=size,
        )
        if len(raw) != size or b"\0" in raw:
            raise ValueError(
                f"Requested file is binary or differs from its recorded size: {path}"
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"Requested file is not valid UTF-8: {path}") from error
        remaining -= size + len(encoded_path)
        entries.append({"path": path, "blob_sha": blob_sha, "content": content})

    task = {
        "schema_version": 1,
        "repository": repository,
        "repository_url": repository_url,
        "base_sha": commit,
        "kind": kind,
        "objective": objective.strip(),
        "target": target,
        "files": entries,
        "validation_status": "not_run",
        "hints": campaign_hints(entries, kind, target),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    task["id"] = task_id(task)
    validate_task(task, limits["max_context_bytes"])
    return task


def bundle_command(args, config, state):
    from .cli import MAX_INPUT_BYTES, _emit, _write_json

    task = prepare_bundle(
        args.checkout,
        args.repository_url,
        args.commit,
        args.kind,
        args.objective,
        args.target,
        args.file,
        config["limits"],
    )
    if (
        len(json.dumps(task, indent=2, sort_keys=True, ensure_ascii=True)) + 1
        > MAX_INPUT_BYTES
    ):
        raise ValueError(
            "Serialized task exceeds the 2 MiB import limit. Select fewer files."
        )
    path = _write_json(args.out or state / "tasks" / f"{task['id']}.json", task)
    _emit(
        {
            "status": "bundle_prepared",
            "repository_url": task["repository_url"],
            "task_id": task["id"],
            "base_sha": task["base_sha"],
            "files": [item["path"] for item in task["files"]],
            "task": str(path),
            "tests": "not_run",
            "calls_made": 0,
        }
    )
    return 0
