"""Shareable, bounded GitHub repository groups with atomic local persistence.

A stable advisory sidecar lock serializes this application's readers/writers.
It is intentionally retained: deleting a lock file can split concurrent users
across different lock inodes. External editors should save atomically; changes
observed before replacement abort the write instead of overwriting their data.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

from .github import validate_repo

MAX_FILE_BYTES = 1024 * 1024
MAX_GROUPS = 100
MAX_REPOSITORIES = 1000
LOCK_TIMEOUT_SECONDS = 5


def normalize_repository(value):
    """Accept owner/name, a GitHub HTTPS URL, or a GitHub SSH clone address."""
    if not isinstance(value, str):
        raise ValueError("Repository must be owner/name or a GitHub HTTPS/SSH URL")
    value = value.strip()
    if not value or len(value) > 2048 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Repository contains invalid whitespace or characters")
    if "?" in value or "#" in value:
        raise ValueError("Repository URLs cannot contain queries or fragments")
    address = value
    clone_address = False
    if value.lower().startswith("git@github.com:"):
        address = value[len("git@github.com:"):]
        clone_address = True
    elif "://" in value:
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise ValueError("Invalid GitHub repository URL") from None
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
            raise ValueError("Repository URLs must use https://github.com without credentials or a port")
        address = parsed.path[1:] if parsed.path.startswith("/") else parsed.path
        if address.endswith("/"):
            address = address[:-1]
        clone_address = True
    if clone_address and address.lower().endswith(".git"):
        address = address[:-4]
    return validate_repo(address).lower()


def normalize_repository_exclusion(value):
    """Accept a repository reference or an owner-wide exclusion."""
    if isinstance(value, str):
        value = value.strip()
        if value.endswith("/*"):
            owner = normalize_repository(value[:-1] + "placeholder").split("/", 1)[0]
            return f"{owner}/*"
    return normalize_repository(value)


def _group_name(value):
    if not isinstance(value, str):
        raise ValueError("Group name must be nonempty text")
    value = value.strip()
    if not 1 <= len(value) <= 80 or any(not char.isprintable() for char in value):
        raise ValueError("Group name must contain 1–80 printable characters")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("Group name must be valid Unicode") from None
    return value


def _entries(values):
    if not isinstance(values, list):
        raise ValueError("Repositories must be an array of strings")
    result, seen = [], set()
    for value in values:
        name = normalize_repository(value)
        if name not in seen:
            seen.add(name)
            result.append(name)
            if len(result) > MAX_REPOSITORIES:
                raise ValueError(f"A repository registry supports at most {MAX_REPOSITORIES} unique repositories")
    return result


def _unique(groups):
    return _entries([repository for name in sorted(groups) for repository in groups[name]])


def _registry(value):
    if (not isinstance(value, dict) or set(value) != {"schema_version", "groups"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or not isinstance(value["groups"], dict)):
        raise ValueError("Repository registry needs schema_version = 1 and a groups object")
    if len(value["groups"]) > MAX_GROUPS:
        raise ValueError(f"A repository registry supports at most {MAX_GROUPS} groups")
    groups = {}
    for name, repositories in value["groups"].items():
        normalized = _group_name(name)
        if normalized in groups:
            raise ValueError("Repository registry contains colliding group names")
        groups[normalized] = _entries(repositories)
    _unique(groups)
    return {"schema_version": 1, "groups": groups}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Repository JSON contains duplicate object keys")
        result[key] = value
    return result


def _json(text):
    try:
        return json.loads(text, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError("Repository file contains invalid or duplicate-key JSON") from None


def _read_bounded(path):
    with path.open("rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("Repository file exceeds the 1 MiB limit")
    return raw


def _decode(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("Repository file must be UTF-8 text") from None


@contextmanager
def exclusive_lock(lock_path, *, label='Repository registry'):
    """Serialize writers on this host using a durable sidecar."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while not acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError(f"{label} is busy; try again after the other writer finishes") from None
                time.sleep(min(0.05, remaining))
        # Windows can lock byte zero beyond EOF. Only the lock owner may
        # write the marker that older clients expect on subsequent opens.
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        yield
    finally:
        try:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

class RepositoryStore:
    def __init__(self, path):
        if not isinstance(path, (str, Path)) or not str(path):
            raise ValueError("Repository registry must name a JSON file")
        self.path = Path(path).resolve()
        self.lock_path = self.path.with_name("." + self.path.name + ".lock")

    def _locked(self):
        return exclusive_lock(self.lock_path)

    def _read(self):
        try:
            raw = _read_bounded(self.path)
        except FileNotFoundError:
            return {"schema_version": 1, "groups": {"default": []}}, None
        return _registry(_json(_decode(raw))), raw

    def _write(self, document, original):
        document = _registry(document)
        encoded = (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            raise ValueError("Repository registry would exceed the 1 MiB limit")
        descriptor, temporary = tempfile.mkstemp(prefix=".oss-sweep-repos-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                current = _read_bounded(self.path)
            except FileNotFoundError:
                current = None
            if current != original:
                raise ValueError("Repository registry changed during the update; no replacement was made")
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def add(self, repositories, group="default"):
        group, requested = _group_name(group), _entries(repositories)
        with self._locked():
            document, original = self._read()
            current = document["groups"].setdefault(group, [])
            added = [name for name in requested if name not in current]
            already = [name for name in requested if name in current]
            current.extend(added)
            self._write(document, original)
            return {"group": group, "added": added, "already_present": already, "repositories": list(current)}

    def remove(self, repositories, group="default"):
        group, requested = _group_name(group), _entries(repositories)
        with self._locked():
            document, original = self._read()
            if group not in document["groups"]:
                raise ValueError(f"Unknown repository group: {group}")
            current = document["groups"][group]
            removed = [name for name in requested if name in current]
            missing = [name for name in requested if name not in current]
            remaining = [name for name in current if name not in removed]
            document["groups"][group] = remaining
            self._write(document, original)
            return {"group": group, "removed": removed, "missing": missing, "repositories": remaining}

    def list(self, group=None):
        group = _group_name(group) if group is not None else None
        with self._locked():
            document, _ = self._read()
            groups = document["groups"]
            if group is not None:
                if group not in groups:
                    raise ValueError(f"Unknown repository group: {group}")
                groups = {group: groups[group]}
            return {"groups": groups, "count": len(_unique(groups)), "count_basis": "unique_repositories",
                    "group_count": len(groups), "membership_count": sum(len(values) for values in groups.values())}

    def resolve(self, group=None):
        return _unique(self.list(group)["groups"])

    def import_file(self, path, group="default"):
        path = Path(path)
        text = _decode(_read_bounded(path))
        stripped = text.lstrip()
        if path.suffix.lower() == ".json" or stripped.startswith(("{", "[")):
            value = _json(text)
            if isinstance(value, list):
                repositories = value
            elif isinstance(value, dict) and "groups" in value:
                repositories = _unique(_registry(value)["groups"])
            elif isinstance(value, dict) and isinstance(value.get("repositories"), list):
                repositories = []
                for entry in value["repositories"]:
                    if not isinstance(entry, dict) or not isinstance(entry.get("repository"), str):
                        raise ValueError("Discovery import needs repository entries containing owner/name")
                    repositories.append(entry["repository"])
            else:
                raise ValueError("Import JSON must be a repository array, discovery result or repository registry")
        else:
            repositories = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        return self.add(repositories, group)
