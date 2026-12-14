"""Install the public skill with private machine pointers; never replaces a skill."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib


_PROBE = "import importlib.util,sys;sys.exit(0 if importlib.util.find_spec('oss_sweep') else 1)"
_EXCLUDED = {"skill.local.json", "__pycache__", ".git", ".venv", "venv", ".oss-sweep", ".pytest_cache", "oss-sweep.toml", ".env"}


def _is_link(path):
    try:
        value = path.lstat()
        return stat.S_ISLNK(value.st_mode) or bool(getattr(value, "st_file_attributes", 0) & 0x400)
    except FileNotFoundError:
        return False


def _direct_path(value, name):
    if not isinstance(value, (str, Path)) or not str(value):
        raise ValueError(f"{name} must name a directory")
    path = Path(value).expanduser()
    if ".." in path.parts or _is_link(path):
        raise ValueError(f"{name} must use a direct path without symlinks or '..' traversal")
    path = path.resolve()
    if path == path.parent:
        raise ValueError(f"{name} cannot be a filesystem root")
    return path


def _validate_project_root(value):
    root = _direct_path(value, "Project root")
    manifest, entrypoint = root / "pyproject.toml", root / "oss_sweep" / "__main__.py"
    try:
        if not root.is_dir() or not entrypoint.is_file() or _is_link(entrypoint) or _is_link(manifest):
            raise ValueError("Missing module")
        with manifest.open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError("Excessive manifest")
        data = tomllib.loads(raw.decode("utf-8"))
        if not isinstance(data.get("project"), dict) or data["project"].get("name") != "oss-sweep":
            raise ValueError("Wrong project")
    except (OSError, ValueError, RuntimeError, RecursionError):
        raise ValueError("Project root must contain the oss-sweep pyproject.toml and oss_sweep/__main__.py") from None
    return root


def _package_available():
    try:
        return subprocess.run([sys.executable, "-I", "-c", _PROBE], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False).returncode == 0
    except OSError:
        return False


def _skill_files(source):
    if not source.is_dir():
        raise ValueError("Skill source must be an existing directory")
    files, total = [], 0
    for current, directories, names in os.walk(source, followlinks=False):
        current = Path(current)
        for name in directories + names:
            if _is_link(current / name):
                raise ValueError("Skill source cannot contain symlinks or junctions")
        directories[:] = [name for name in directories if name.casefold() not in _EXCLUDED]
        for name in names:
            if name.casefold() in _EXCLUDED or name.lower().endswith((".pyc", ".pyo", ".local.json")) or name.lower().startswith(".env."):
                continue
            path = current / name
            value = path.lstat()
            if not stat.S_ISREG(value.st_mode):
                raise ValueError("Skill source may contain only regular files and directories")
            total += value.st_size
            files.append(path.relative_to(source))
            if len(files) > 200 or total > 8 * 1024 * 1024:
                raise ValueError("Skill source exceeds the 200-file or 8 MiB installation limit")
    required = {Path("SKILL.md"), Path("scripts") / "oss_sweep.py"}
    if not required.issubset(files):
        raise ValueError("Skill source needs SKILL.md and scripts/oss_sweep.py")
    try:
        raw = (source / "SKILL.md").read_bytes()
        if len(raw) > 65536:
            raise ValueError("Excessive skill metadata")
        lines = raw.decode("utf-8").splitlines()
        if not lines or lines[0] != "---":
            raise ValueError("Missing frontmatter")
        end = lines.index("---", 1)
        names = [line for line in lines[1:end] if re.match(r"^name\s*:", line)]
        if len(names) != 1 or not re.fullmatch(r"name\s*:\s*(?:oss-sweep|'oss-sweep'|\"oss-sweep\")\s*", names[0]):
            raise ValueError("Wrong skill name")
        if not any(re.match(r"^description\s*:\s*\S", line) for line in lines[1:end]):
            raise ValueError("Missing description")
    except (ValueError, UnicodeError):
        raise ValueError("SKILL.md needs valid frontmatter with name: oss-sweep and a description") from None
    return files


def install_skill(source: Path, destination: Path, project_root: Path | None = None,
                  workspace: Path | None = None, *, managed_launcher: Path | None = None) -> dict:
    """Stage and install a new copy; existing destinations are always refused.

    A checkout pointer uses the validated source tree. ``project_root=None``
    selects the package installed in this interpreter; its shared workspace is
    persisted from the installer invocation unless explicitly supplied.
    """
    source = _direct_path(source, "Skill source")
    destination = _direct_path(destination, "Skill destination")
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError("Skill source and destination must not contain each other")
    if destination.exists() or _is_link(destination):
        raise ValueError("Skill destination already exists; no files were replaced. Choose a new --path or review the existing installation.")
    root = _validate_project_root(project_root) if project_root is not None else None
    if root is None and not _package_available():
        raise ValueError("OSS Sweep is not installed in this interpreter; supply the trusted project_root checkout")
    shared = _direct_path(workspace if workspace is not None else (root if root is not None else Path.cwd()), "Workspace")
    if not shared.is_dir():
        raise ValueError("Workspace must already be a directory")
    files = _skill_files(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = destination.parent / f".{destination.name}.oss-sweep-install.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError("Another skill installation is in progress; inspect the destination before retrying") from None
    stage = None
    try:
        if destination.exists() or _is_link(destination):
            raise ValueError("Skill destination already exists; no files were replaced")
        stage = Path(tempfile.mkdtemp(prefix=".oss-sweep-install-", dir=destination.parent))
        for relative in files:
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target, follow_symlinks=False)
        _skill_files(stage)
        pointer = stage / "skill.local.json"
        settings = {"project_root": str(root) if root is not None else None, "workspace": str(shared)}
        if managed_launcher is not None:
            settings["managed_launcher"] = str(managed_launcher)
        pointer.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)
        if destination.exists() or _is_link(destination):
            raise ValueError("Skill destination appeared during installation; no files were replaced")
        os.rename(stage, destination)
        stage = None
    finally:
        try:
            if stage is not None and stage.exists():
                resolved = stage.resolve()
                if resolved.parent != destination.parent.resolve() or not resolved.name.startswith(".oss-sweep-install-"):
                    raise RuntimeError("Refusing to remove an unexpected staging path")
                shutil.rmtree(stage)
        finally:
            os.close(descriptor)
            lock.unlink(missing_ok=True)
    return {"status": "skill_installed", "name": "oss-sweep", "source": str(source),
            "destination": str(destination), "project_root": str(root) if root is not None else None,
            "workspace": str(shared), "launcher": str(destination / "scripts" / "oss_sweep.py")}
