"""Fetch one tested upstream snapshot without Git credentials or a local checkout."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT = "oss-sweep"
REPOSITORY_ID = 1457939526
WORKFLOW = "ci.yml"
_API = f"https://api.github.com/repos/M-Colley/{PROJECT}"
_MAX_DOWNLOAD = 16 * 1024**2
_MAX_FILES = 2048
_MAX_EXPANDED = 32 * 1024**2
_SHA = re.compile("[0-9a-f]{40}")


class _Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("Unexpected redirect from upstream")


def _read(url: str, limit: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": f"{PROJECT}-updater"})
    with urllib.request.build_opener(_Direct).open(request, timeout=8) as response:
        raw = response.read(limit + 1)
        if response.status != 200 or len(raw) > limit:
            raise RuntimeError("Unexpected upstream response")
        return raw


def _get(path: str) -> dict:
    return json.loads(_read(_API + path, 2 * 1024**2))


def _candidate(current: str | None) -> str | None:
    runs = _get(f"/actions/workflows/{WORKFLOW}/runs?event=push&branch=main&per_page=1")
    run = runs["workflow_runs"][0]
    sha = run["head_sha"]
    if (
        run["head_repository"]["id"] != REPOSITORY_ID
        or run["repository"]["id"] != REPOSITORY_ID
        or run["path"] != f".github/workflows/{WORKFLOW}"
        or run["event"] != "push"
        or run["head_branch"] != "main"
        or not _SHA.fullmatch(sha)
    ):
        raise RuntimeError("Unexpected CI source")
    if current == sha:
        return None
    if run["status"] != "completed" or run["conclusion"] != "success":
        raise RuntimeError("The latest main build has not passed CI")
    if _get("/git/ref/heads/main")["object"]["sha"] != sha:
        raise RuntimeError("The tested revision differs from main")
    if current is not None and (
        not _SHA.fullmatch(current)
        or _get(f"/compare/{current}...{sha}?per_page=1")["status"] != "ahead"
    ):
        raise RuntimeError("Refusing to follow a divergent or older revision")
    return sha


def _safe_path(name: str) -> bool:
    return all(
        re.fullmatch(r"[A-Za-z0-9_.@+-]+", part)
        and not part.endswith(".")
        and part.lower() != ".git"
        and not re.fullmatch(r"(?i:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", part)
        for part in name.split("/")
    )


def _stage(sha: str, root: Path) -> None:
    tree = _get(f"/git/trees/{sha}?recursive=1")
    if tree["truncated"] or not 0 < len(tree["tree"]) <= _MAX_FILES:
        raise RuntimeError("Incomplete or excessive Git tree")
    expected = {}
    for item in tree["tree"]:
        if item["type"] == "tree":
            continue
        path = item["path"]
        if (
            item["mode"] not in {"100644", "100755"}
            or item["type"] != "blob"
            or not _safe_path(path)
            or path in expected
        ):
            raise RuntimeError("Unsupported source entry")
        expected[path] = item["sha"]
    if not expected:
        raise RuntimeError("Empty source tree")

    url = f"https://codeload.github.com/M-Colley/{PROJECT}/zip/{sha}"
    prefix = f"{PROJECT}-{sha}/"
    with zipfile.ZipFile(io.BytesIO(_read(url, _MAX_DOWNLOAD))) as archive:
        if archive.comment != sha.encode() or len(archive.filelist) > _MAX_FILES + 1:
            raise RuntimeError("Unexpected source archive")
        remaining = _MAX_EXPANDED
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            name = entry.filename.removeprefix(prefix)
            remaining -= entry.file_size
            if name == entry.filename or name not in expected or remaining < 0:
                raise RuntimeError("Unexpected file or size in source archive")
            data = archive.read(entry)
            header = f"blob {len(data)}\0".encode()
            if hashlib.sha1(
                header + data, usedforsecurity=False
            ).hexdigest() != expected.pop(name):
                raise RuntimeError("Source file differs from its Git object")
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(data)
    if expected:
        raise RuntimeError("Missing files in source archive")


def latest(current_sha: str | None, destination: Path) -> str | None:
    """Stage a complete new version, or leave the existing installation untouched."""
    try:
        sha = _candidate(current_sha)
        if sha is None:
            return None
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            new = Path(temp) / "source"
            new.mkdir()
            _stage(sha, new)
            if destination.exists() or destination.is_symlink():
                raise RuntimeError("Update destination already exists")
            new.rename(destination)
        return sha
    except RuntimeError:
        raise
    except Exception as error:
        raise RuntimeError(
            f"Could not verify upstream source ({type(error).__name__})"
        ) from error
