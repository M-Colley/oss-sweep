"""Install a private launcher. The same file also runs as the isolated entry point."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

_INTERVAL = 86400
_COMMANDS = ("status", "enable", "disable", "refresh", "rollback")
_LAUNCHER = "oss-sweep.py"
_MANIFEST = "updates.json"


def _save(root, state):
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".updates-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, root / _MANIFEST)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _digest(tree):
    """Hash regular files and names, excluding Python's disabled bytecode caches."""
    if tree.is_symlink() or tree.is_junction() or not tree.is_dir():
        raise ValueError("Missing or linked managed version")
    digest = hashlib.sha256()
    for path in sorted(tree.rglob("*")):
        name = path.relative_to(tree)
        if path.is_symlink() or path.is_junction():
            raise ValueError("Managed versions cannot contain links")
        if path.is_dir() or "__pycache__" in name.parts:
            continue
        if not path.is_file() or path.suffix == ".pyc":
            raise ValueError("Unexpected file in managed version")
        digest.update(name.as_posix().encode("utf-8") + b"\0")
        with path.open("rb") as file:
            digest.update(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def _version(root, entry):
    if not entry or not re.fullmatch("[0-9a-f]{40}", entry["sha"]):
        raise ValueError("No valid managed version is available")
    tree = root / "versions" / entry["sha"]
    if tree.resolve() != tree or _digest(tree) != entry["digest"]:
        raise ValueError(
            "Managed source changed. Use updates rollback or install in a new directory."
        )
    return tree


def _stage(root, current, fetch):
    with tempfile.TemporaryDirectory(dir=root, prefix=".incoming-") as temp:
        source = Path(temp) / "source"
        sha = fetch(current["sha"] if current else None, source)
        if sha is None and current:
            return current
        if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("No verified upstream revision is available")
        if not all(
            (source / "oss_sweep" / name).is_file()
            for name in ("__init__.py", "cli.py", "verified_source.py", "managed.py")
        ):
            raise ValueError("Incomplete managed version")
        entry = {"sha": sha, "digest": _digest(source)}
        # Exercise the real CLI without loading a model, user configuration or GitHub.
        probe = (
            "import sys;sys.path.insert(0,sys.argv[1]);from oss_sweep.cli import main;"
            "raise SystemExit(main(['monitor','--help'],managed_launcher=sys.argv[2]))"
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                f"pycache_prefix={temp}/empty",
                "-c",
                probe,
                str(source),
                str(root / _LAUNCHER),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if result.returncode:
            raise ValueError("The candidate version failed its isolated startup check")
        dest = root / "versions" / sha
        if not dest.exists():
            source.rename(dest)
        _version(root, entry)
        return entry


def install(destination, gh=None):
    """Install only into a new dedicated directory, publishing a complete tree."""
    from .verified_source import latest

    root = Path(destination).expanduser()
    root = root.parent.resolve() / root.name
    if (
        root.exists()
        or root.is_symlink()
        or root.is_junction()
        or root.name in ("", "..")
    ):
        raise ValueError(
            "Select a new managed directory. Existing paths are never replaced."
        )
    if gh is not None:
        gh = Path(gh).expanduser().resolve(strict=True)
        if not gh.is_file() or gh.name.lower() not in ("gh", "gh.exe"):
            raise ValueError("--gh must point to the GitHub CLI executable")
    root.parent.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    with tempfile.TemporaryDirectory(
        dir=root.parent, prefix=".oss-sweep-install-"
    ) as temp:
        stage = Path(temp) / "install"
        stage.mkdir(mode=0o700)
        (stage / "versions").mkdir()
        shutil.copyfile(__file__, stage / _LAUNCHER)
        try:
            active = _stage(stage, None, latest)
        except (RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError(
                "Could not install the latest verified OSS Sweep version"
            ) from error
        state = {
            "active": active,
            "previous": None,
            "enabled": True,
            "checked": int(time.time()),
            "failed": False,
            "gh": str(gh) if gh else None,
        }
        _save(stage, state)
        if root.exists() or root.is_symlink() or root.is_junction():
            raise ValueError("Managed installation path appeared during setup")
        stage.rename(root)
    return {
        "status": "managed_installed",
        "launcher": str(root / _LAUNCHER),
        "revision": active["sha"],
        "check_interval_hours": 24,
    }


def _read(root):
    with (root / _MANIFEST).open("rb") as file:
        state = json.loads(file.read(8193))
    if (
        not isinstance(state, dict)
        or type(state.get("enabled")) is not bool
        or type(state.get("checked")) is not int
        or type(state.get("failed")) is not bool
    ):
        raise ValueError("Invalid managed state")
    return state


def _select(root, action, *, now):
    """Serialize updates. A second launch can safely run its current snapshot."""
    with closing(
        sqlite3.connect(root / "updates.lock", timeout=0, isolation_level=None)
    ) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if (
                action not in (None, "skip", "status")
                or error.sqlite_errorcode != sqlite3.SQLITE_BUSY
            ):
                raise
            action = action or "skip"
        state = _read(root)
        if action == "rollback":
            _version(root, state["previous"])
            state.update(
                active=state["previous"], previous=None, enabled=False, failed=False
            )
        elif action in ("enable", "disable"):
            state.update(enabled=action == "enable")
        elif action == "refresh" or (
            action is None and state["enabled"] and now - state["checked"] >= _INTERVAL
        ):
            active = _version(root, state["active"])
            state["checked"] = now
            try:
                fetch = runpy.run_path(
                    str(active / "oss_sweep" / "verified_source.py")
                )["latest"]
                candidate = _stage(root, state["active"], fetch)
            except (
                OSError,
                RuntimeError,
                ValueError,
                subprocess.SubprocessError,
                ImportError,
                SyntaxError,
                KeyError,
            ):
                state["failed"] = True
                _save(root, state)
                if action == "refresh":
                    raise ValueError(
                        "Update failed. The active version is unchanged."
                    ) from None
                print(
                    "OSS Sweep update unavailable. Using the last verified version.",
                    file=sys.stderr,
                )
                return state, active
            state["failed"] = False
            if candidate != state["active"]:
                state.update(previous=state["active"], active=candidate)
        else:
            return state, _version(root, state["active"])
        tree = _version(root, state["active"])
        _save(root, state)
        return state, tree


def launch(root, args):
    if not sys.flags.isolated or sys.version_info < (3, 13):
        print("Run the managed launcher with Python 3.13+ and -I.", file=sys.stderr)
        return 2
    sys.dont_write_bytecode = True
    sys.pycache_prefix = str(root / (".unused-" + uuid4().hex))
    action = None
    if args[:1] == ["updates"]:
        if len(args) != 2 or args[1] not in _COMMANDS:
            print("Use updates " + "|".join(_COMMANDS), file=sys.stderr)
            return 2
        action = args[1]
    elif args[:1] == ["--no-update"]:
        action, args = "skip", args[1:]
    elif not args or any(arg in ("--help", "-h") for arg in args):
        action = "skip"
    try:
        state, tree = _select(root, action, now=int(time.time()))
        if action in _COMMANDS:
            print(json.dumps(state, sort_keys=True))
            return 0
        if state["gh"]:
            os.environ["PATH"] = (
                str(Path(state["gh"]).parent) + os.pathsep + os.environ.get("PATH", "")
            )
    except (
        OSError,
        ValueError,
        sqlite3.Error,
        KeyError,
        TypeError,
        RecursionError,
    ) as exc:
        print(f"OSS Sweep managed installation error. {exc}", file=sys.stderr)
        return 2
    sys.path.insert(0, str(tree))
    from oss_sweep.cli import main

    return main(args, managed_launcher=root / _LAUNCHER)


if __name__ == "__main__":
    # pythonw has no attached console. Keep the scheduled monitor's output local.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    raise SystemExit(launch(Path(__file__).resolve().parent, sys.argv[1:]))
