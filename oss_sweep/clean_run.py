"""Run one operator-approved recipe on an isolated, disposable test host."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from . import gate
from .bundle import git_context
from .tasks import portable_path_set, safe_source_path

SCHEMA = "oss-sweep-clean-run-v1"
LOG_LIMIT = 2 * 1024 * 1024
TREE_LIMIT = 128 * 1024 * 1024
FIELDS = {
    "environment",
    "regression",
    "before_exit",
    "after_exit",
    "suite",
    "suite_exit",
    "failure",
}


def _hex(value, size=64):
    return (
        isinstance(value, str)
        and len(value) == size
        and re.fullmatch("[0-9a-f]+", value)
    )


def _fixtures(paths):
    if not isinstance(paths, list) or len(paths) > 25:
        raise ValueError("Provide up to 25 explicit test fixture paths")
    portable_path_set(paths)
    for name in paths:
        path = Path(name)
        if not (
            path.name.startswith("test_")
            or path.name.endswith("_test.py")
            or set(path.parts[:-1]) & {"test", "tests", "fixtures"}
        ):
            raise ValueError("Only test files may be overlaid from the head")


def validate_receipt(receipt, identity, platform, run, *, performance=False):
    """Check a receipt against a pinned patch and the public evidence fields."""
    keys = {
        "schema",
        "base",
        "head",
        "patch_sha256",
        "platform",
        "run",
        "logs_sha256",
        "fixtures",
        "recipe_sha256",
    }
    if (
        not isinstance(receipt, dict)
        or set(receipt) != keys
        or receipt["schema"] != SCHEMA
    ):
        raise ValueError("Supply the original clean run receipt")
    if platform not in (*gate.PLATFORMS, "macos") or platform != receipt["platform"]:
        raise ValueError("Clean run platform differs from the evidence")
    for field in ("base", "head", "patch_sha256"):
        if not _hex(receipt[field], 64 if field == "patch_sha256" else 40) or receipt[
            field
        ] != identity.get(field):
            raise ValueError(f"Clean run {field} differs from the reviewed patch")
    logs = receipt["logs_sha256"]
    fixtures = receipt["fixtures"]
    stages = {"before", "after", "suite"} | ({"base_suite"} if performance else set())
    if (
        not isinstance(logs, dict)
        or set(logs) != stages
        or not isinstance(fixtures, dict)
        or not all(
            _hex(v)
            for v in [*logs.values(), *fixtures.values(), receipt["recipe_sha256"]]
        )
    ):
        raise ValueError("Missing or invalid clean run digests")
    _fixtures(list(fixtures))
    recorded = receipt["run"]
    fields = FIELDS | ({"base_suite_exit"} if performance else set())
    if (
        not isinstance(run, dict)
        or not isinstance(recorded, dict)
        or set(recorded) != fields
    ):
        raise ValueError("Incomplete clean run commands or results")
    for field, value in recorded.items():
        public = run.get(field, "" if performance and field == "failure" else None)
        if type(value) is not type(public) or value != public:
            raise ValueError(f"Clean run {field} differs from evidence")
        if field.endswith("_exit"):
            if type(value) is not int or not (
                1 <= value <= 255
                if field == "before_exit" and not performance
                else value == 0
            ):
                raise ValueError(f"Invalid clean run {field}")
        elif field == "failure" and performance:
            if value != "":
                raise ValueError("Expected passing performance checks")
        else:
            gate._text(value, field)


def _snapshot(checkout, revision):
    """Use literal Git blobs. Never apply working-tree filters or export attributes."""
    git, env = git_context(checkout)

    def inspect(*args, data=b""):
        return subprocess.run(
            [
                git,
                "--no-lazy-fetch",
                "--no-replace-objects",
                "-C",
                str(checkout),
                *args,
            ],
            env=env,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        ).stdout

    listing = inspect("ls-tree", "-rlz", "--full-tree", revision).split(b"\0")[:-1]
    if not 1 <= len(listing) <= 20000:
        raise ValueError("Choose a tree with 1 to 20000 regular files")
    entries = []
    total = 0
    for entry in listing:
        meta, _, path = entry.partition(b"\t")
        mode, kind, oid, size = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(
                "Submodules and symlinks require a dedicated verification environment"
            )
        total += int(size)
        entries.append((path.decode(), oid, int(size), mode == b"100755"))
    if total > TREE_LIMIT:
        raise ValueError("Snapshot exceeds 128 MiB")
    portable_path_set(name for name, *_ in entries)
    raw = inspect(
        "cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid, *_ in entries)
    )
    result = {}
    offset = 0
    for name, oid, size, executable in entries:
        header = oid + b" blob " + str(size).encode() + b"\n"
        if not raw.startswith(header, offset):
            raise ValueError("Git returned an unexpected blob")
        offset += len(header)
        result[name] = (memoryview(raw)[offset : offset + size], executable)
        offset += size
        if raw[offset : offset + 1] != b"\n":
            raise ValueError("Truncated Git blob")
        offset += 1
    return result


def _environment(root):
    home = root / "home"
    home.mkdir()
    temp = root / "tmp"
    temp.mkdir()
    env = {
        name: str(home)
        for name in (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
        )
    }
    env.update(
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        LANG="C.UTF-8",
        TZ="UTC",
    )
    paths = [str(Path(sys.executable).parent)]
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
        paths.append(str(Path(env["SystemRoot"]) / "System32"))
    else:
        paths.extend(os.defpath.split(os.pathsep))
    env["PATH"] = os.pathsep.join(paths)
    return env


def _terminate(process):
    try:
        if os.name == "nt":
            subprocess.run(
                [
                    str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                    "/PID",
                    str(process.pid),
                    "/F",
                    "/T",
                ],
                capture_output=True,
                timeout=5,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        process.kill()


def _execute(snapshot, command, timeout):
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as output:
        root = Path(folder)
        cwd = root / "source"
        for name, (content, executable) in snapshot.items():
            path = cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as file:
                file.write(content)
            if executable:
                path.chmod(0o755)
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            [sys.executable, *command[1:]],
            cwd=cwd,
            env=_environment(root),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        ) as process:
            while process.poll() is None:
                if (
                    time.monotonic() > deadline
                    or os.fstat(output.fileno()).st_size > LOG_LIMIT
                ):
                    _terminate(process)
                    raise ValueError("Test exceeded its time or output limit")
                time.sleep(0.03)
        output.seek(0)
        data = output.read(LOG_LIMIT + 1)
        if len(data) > LOG_LIMIT:
            raise ValueError("Test output exceeded 2 MiB")
        return process.returncode, data


def _command(argv):
    if (
        not isinstance(argv, list)
        or not 2 <= len(argv) <= 60
        or argv[0] != "python"
        or any(not isinstance(a, str) or not a or not a.isprintable() for a in argv)
    ):
        raise ValueError("Supply a Python command as an argument list")
    if argv[1] == "-m":
        if len(argv) < 3 or not re.fullmatch(
            r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*", argv[2]
        ):
            raise ValueError("Select a Python test module")
    elif (
        argv[1].startswith("-")
        or not safe_source_path(argv[1])
        or not argv[1].endswith(".py")
    ):
        raise ValueError("Use python -m MODULE or python SCRIPT.py")
    return gate._text(shlex.join(argv), "command")


def verify(args):
    with args.recipe.open("rb") as f:
        raw = f.read(16385)
    if len(raw) > 16384:
        raise ValueError("Recipe exceeds 16 KiB")
    recipe = gate.parse_object(raw.decode("utf-8-sig"))
    mode = recipe.get("mode", "regression")
    if mode not in ("regression", "performance") or set(recipe) - {
        "mode",
        "before_exit",
        "failure",
        "fixtures",
        "timeout",
        "regression",
        "suite",
    }:
        raise ValueError("Check recipe fields and mode")
    performance = mode == "performance"
    timeout = recipe.get("timeout", 60)
    if type(timeout) is not int or not 1 <= timeout <= 900:
        raise ValueError("Timeout must be 1 to 900 seconds")
    before = recipe.get("before_exit", 0)
    symptom = recipe.get("failure", "")
    if type(before) is not int or (performance and (before != 0 or symptom != "")):
        raise ValueError("Performance checks must pass on both revisions")
    if not performance and (
        not 1 <= before <= 255 or len(gate._text(symptom, "failure")) < 8
    ):
        raise ValueError("Provide the expected failing exit code and diagnostic line")
    fixtures = recipe.get("fixtures", [])
    _fixtures(fixtures)
    commands = {key: _command(recipe.get(key)) for key in ("regression", "suite")}
    if not _hex(args.base, 40) or not _hex(args.head, 40):
        raise ValueError("Use full lowercase commit IDs")
    checkout = args.checkout.resolve(strict=True)
    if args.output.resolve().is_relative_to(checkout):
        raise ValueError("Keep the receipt outside the source checkout")
    stages = [("before", "regression"), ("after", "regression"), ("suite", "suite")]
    if performance:
        stages.append(("base_suite", "suite"))
    log_paths = {name: Path(f"{args.output}.{name}.log") for name, _ in stages}
    if any(os.path.lexists(p) for p in (args.output, *log_paths.values())):
        raise ValueError("Choose a fresh output filename for this run")
    diff = gate.read_patch(checkout, {"base_sha": args.base, "files": []}, args.head)
    if not diff:
        raise ValueError("Verify a nonempty patch")
    base = _snapshot(checkout, args.base)
    head = _snapshot(checkout, args.head)
    if not set(fixtures) <= head.keys():
        raise ValueError("Every fixture must be a regular file in the head")
    regression_base = {**base, **{path: head[path] for path in fixtures}}
    portable_path_set(regression_base)
    system = platform.system().lower().replace("darwin", "macos")
    env = f"{system} {platform.release()} {platform.machine()} Python {platform.python_version()}"
    run = dict(environment=env, **commands, failure=symptom)
    logs = {}
    for stage, key in stages:
        snapshot = (
            regression_base
            if stage == "before"
            else base
            if stage == "base_suite"
            else head
        )
        code, data = _execute(snapshot, recipe[key], timeout)
        with log_paths[stage].open("xb") as file:
            file.write(data)
        logs[stage] = sha256(data).hexdigest()
        run[stage + "_exit"] = code
        if code != (before if stage == "before" else 0):
            raise ValueError(f"Unexpected {stage} exit {code}. Inspect its log")
        text = data.decode("utf-8", errors="replace")
        if symptom and (symptom in text.splitlines()) != (stage == "before"):
            raise ValueError(
                f"Expected diagnostic mismatch on {stage}. Inspect its log"
            )
        if re.search(r"^Ran 0 tests in ", text, re.MULTILINE):
            raise ValueError(f"No tests executed on {stage}")
        if key == "regression" and re.search(
            r"\b(?:skipped=[1-9]|expected failures=[1-9]|[1-9]\d* (?:skipped|xfailed)\b)",
            text,
        ):
            raise ValueError(
                f"Regression contained skipped or expected failures on {stage}"
            )
    identity = dict(
        base=args.base, head=args.head, patch_sha256=sha256(diff.encode()).hexdigest()
    )
    receipt = dict(
        schema=SCHEMA,
        **identity,
        platform=system,
        run=run,
        logs_sha256=logs,
        fixtures={p: sha256(head[p][0]).hexdigest() for p in fixtures},
        recipe_sha256=sha256(
            json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    validate_receipt(receipt, identity, system, run, performance=performance)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(receipt, f, indent=2, sort_keys=True)
        f.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("checkout", "recipe", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument(
        "--trusted",
        action="store_true",
        help="I reviewed these commands and commits on a disposable test host",
    )
    args = parser.parse_args(argv)
    if not args.trusted:
        print(
            "Review both revisions and the recipe on a disposable host, then pass --trusted.",
            file=sys.stderr,
        )
        return 2
    try:
        verify(args)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
