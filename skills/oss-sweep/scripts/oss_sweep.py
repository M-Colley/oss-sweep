"""Portable OSS Sweep skill launcher; only Python's standard library is used."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib


_BOOTSTRAP = "import runpy,sys;root=sys.argv.pop(1);sys.path.insert(0,root);runpy.run_module('oss_sweep',run_name='__main__',alter_sys=True)"
_PROBE = "import importlib.util,sys;sys.exit(0 if importlib.util.find_spec('oss_sweep') else 1)"


class SetupError(ValueError):
    pass


def _project_root(value):
    try:
        root = Path(value).expanduser().resolve()
        if not root.is_dir() or not (root / "oss_sweep" / "__main__.py").is_file():
            raise ValueError("Missing module")
        with (root / "pyproject.toml").open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError("Excessive manifest")
        data = tomllib.loads(raw.decode("utf-8"))
        if not isinstance(data.get("project"), dict) or data["project"].get("name") != "oss-sweep":
            raise ValueError("Different project")
        return root
    except (OSError, TypeError, ValueError, RuntimeError, RecursionError):
        raise SetupError("The project root must contain the oss-sweep pyproject.toml and oss_sweep/__main__.py.") from None


def _package_available():
    return subprocess.run([sys.executable, "-I", "-c", _PROBE], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=False).returncode == 0


def _pointer(skill_dir):
    path = skill_dir / "skill.local.json"
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink():
            raise ValueError("Linked pointer")
        with path.open("rb") as handle:
            raw = handle.read(16385)
        if len(raw) > 16384:
            raise ValueError("Excessive pointer")
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("Duplicate pointer key")
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=pairs)
        if not isinstance(value, dict) or "project_root" not in value or set(value) - {"project_root", "workspace", "managed_launcher"}:
            raise ValueError("Invalid fields")
        if "managed_launcher" in value:
            launcher = Path(value["managed_launcher"])
            if not launcher.is_absolute() or launcher.name != "oss-sweep.py" or launcher.is_symlink() or not launcher.is_file():
                raise ValueError("Invalid managed launcher")
        for key in ("project_root", "workspace"):
            item = value.get(key)
            if item is None and (key == "project_root" or value["project_root"] is not None):
                continue
            if not isinstance(item, str) or not item or not Path(item).is_absolute():
                raise ValueError("Paths must be absolute")
        return value
    except (OSError, TypeError, ValueError, RuntimeError, RecursionError):
        raise SetupError("The local skill.local.json pointer is invalid. Reinstall the skill or correct its project_root and workspace paths.") from None


def _locate_root(explicit, pointer, script):
    if explicit is not None:
        return _project_root(explicit)
    configured = os.environ.get("OSS_SWEEP_ROOT")
    if configured:
        if not Path(configured).is_absolute():
            raise SetupError("OSS_SWEEP_ROOT must be an absolute OSS Sweep checkout path.")
        return _project_root(configured)
    if pointer is not None:
        if pointer["project_root"] is not None:
            return _project_root(pointer["project_root"])
        if _package_available():
            return None
        raise SetupError("OSS Sweep is not installed in this Python interpreter. Supply --project-root PATH or install the package in this interpreter.")
    expected = Path("skills") / "oss-sweep" / "scripts" / "oss_sweep.py"
    for parent in script.parents:
        if script.relative_to(parent) == expected:
            try:
                return _project_root(parent)
            except SetupError:
                continue
    if _package_available():
        return None
    raise SetupError("The OSS Sweep checkout was not found. Pass --project-root PATH, set OSS_SWEEP_ROOT, or install this skill from an OSS Sweep checkout.")


def _arguments(argv):
    parser = argparse.ArgumentParser(
        description="Run OSS Sweep from its shared local workspace with isolated imports.",
        usage="%(prog)s [--project-root PATH] [--workspace PATH] [--] OSS_SWEEP_ARGUMENTS...",
        epilog="Launcher flags go before CLI arguments. Example: --project-root PATH --json demo. Use '-- --help' for OSS Sweep's own help.",
    )
    parser.add_argument("--project-root", type=Path, help="Trusted checkout; otherwise use OSS_SWEEP_ROOT, the installed pointer or installed package")
    parser.add_argument("--workspace", type=Path, help="Explicit working-directory override; otherwise use the installed workspace or checkout")
    prefix, index = [], 0
    while index < len(argv):
        item = argv[index]
        if item == "--":
            index += 1
            break
        if item in ("-h", "--help"):
            parser.print_help()
            return None, []
        if item in ("--project-root", "--workspace"):
            prefix.extend(argv[index:index + 2])
            index += 2
        elif item.startswith(("--project-root=", "--workspace=")):
            prefix.append(item)
            index += 1
        else:
            break
    if not argv:
        parser.print_help()
        return None, []
    return parser.parse_args(prefix), argv[index:]


def main(argv=None):
    options, forwarded = _arguments(list(sys.argv[1:] if argv is None else argv))
    if options is None:
        return 0
    try:
        script = Path(__file__).resolve()
        override = options.workspace is not None and (options.project_root is not None or os.environ.get("OSS_SWEEP_ROOT"))
        pointer = None if override else _pointer(script.parent.parent)
        managed = pointer.get("managed_launcher") if pointer and not options.project_root and not os.environ.get("OSS_SWEEP_ROOT") else None
        root = None if managed else _locate_root(options.project_root, pointer, script)
        value = options.workspace if options.workspace is not None else (pointer.get("workspace") if pointer else None)
        if value is None and root is None:
            raise SetupError("Installed-package mode needs a shared workspace. Pass --workspace PATH or reinstall the skill to save that choice.")
        workspace = Path(value).expanduser().resolve() if value is not None else root
        if not workspace.is_dir():
            raise SetupError("The workspace must already be a directory. Create it or pass --workspace PATH.")
        command = ([sys.executable, "-I", managed] if managed else
                   [sys.executable, "-I", "-m", "oss_sweep"] if root is None else
                   [sys.executable, "-I", "-c", _BOOTSTRAP, str(root)])
        return subprocess.run([*command, *forwarded], cwd=workspace, check=False).returncode
    except SetupError as error:
        print(f"OSS Sweep skill setup needed: {error}", file=sys.stderr)
        print("Next: supply --project-root PATH and --workspace PATH, or reinstall the skill from its source checkout.", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError):
        print("OSS Sweep could not start. Check the checkout, workspace and Python interpreter.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
