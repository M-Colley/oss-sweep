"""Bounded local repository selection and optional registry release evidence.

Release hints are data, not compatibility claims. No resolvers, installers,
repository commands or model requests run here. The caller sets the objective.
"""

import copy
import json
import re
import threading
from urllib.parse import urlsplit

from .repositories import normalize_repository, normalize_repository_exclusion
from .tasks import MAX_HINT_BYTES, MAX_METADATA_BYTES, task_id, validate_task

_STATE_LOCK = threading.RLock()
_PYTHON_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\Z")
_NODE_NAME = re.compile(r"(?:@[A-Za-z0-9][A-Za-z0-9._-]*/)?[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_PYTHON_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+){0,5}(?:\.post[0-9]+)?\Z")
_NODE_RELEASE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")


def select_repositories(explicit, groups, store, excludes=(), limit=20):
    """Select an ordered union locally; never silently truncate campaign work."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Repository limit must be an integer from 1 to 100")
    if not isinstance(explicit, list) or not isinstance(groups, list):
        raise ValueError("Explicit repositories and groups must be arrays")
    if isinstance(excludes, (str, bytes)) or not isinstance(excludes, (tuple, list, set, frozenset)):
        raise ValueError("Repository exclusions must be an array of repository references or OWNER/* patterns")
    from .publication import exclusions

    excluded = {normalize_repository_exclusion(value) for value in excludes}
    excluded.update(exclusions())
    candidates = [normalize_repository(value) for value in explicit]
    for group in groups:
        if not isinstance(group, str) or not group.strip():
            raise ValueError("Repository groups must have nonempty names")
        candidates.extend(store.resolve(group))
    if not explicit and not groups:
        candidates = store.resolve()
    selected, seen = [], set()
    for value in candidates:
        name = normalize_repository(value)
        owner = name.split("/", 1)[0]
        if name not in seen and name not in excluded and f"{owner}/*" not in excluded:
            selected.append(name)
            seen.add(name)
    if not selected and candidates:
        raise ValueError("No repositories selected. Repository exclusions matched all candidates. "
                         "Choose another repository or group.")
    if not selected:
        raise ValueError("No repositories selected. Use 'repos add OWNER/REPO', pass repositories/groups, or adjust exclusions.")
    if len(selected) > limit:
        raise ValueError(f"Selected {len(selected)} repositories but the limit is {limit}. "
                         "Choose a smaller group, exclude repositories, or raise the explicit limit (maximum 100).")
    return selected


def _text(value, maximum):
    return isinstance(value, str) and len(value) <= maximum and all(char.isprintable() for char in value)


def _dependencies(inventory):
    if (not isinstance(inventory, dict) or not isinstance(inventory.get("dependencies"), list)
            or len(inventory["dependencies"]) > 500):
        raise ValueError("Dependency inventory needs an array of at most 500 declarations")
    result, seen = [], set()
    for dependency in inventory["dependencies"]:
        if not isinstance(dependency, dict):
            raise ValueError("Dependency declarations must be objects")
        ecosystem = dependency.get("ecosystem", dependency.get("eco"))
        name, specifier = dependency.get("name"), dependency.get("specifier", "")
        if not _text(ecosystem, 32) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", ecosystem):
            raise ValueError("Dependency ecosystem is invalid")
        ecosystem = {"pypi": "python", "npm": "node"}.get(ecosystem.lower(), ecosystem.lower())
        if not _text(name, 200) or not name or not _text(specifier, 512):
            raise ValueError("Dependency name or declared constraint is invalid")
        if ecosystem == "python":
            if not _PYTHON_NAME.fullmatch(name):
                raise ValueError("Dependency distribution name is invalid")
            name = re.sub(r"[-_.]+", "-", name).lower()
        else:
            if not _NODE_NAME.fullmatch(name):
                raise ValueError("Dependency package name is invalid")
            name = name.lower()
        key = (ecosystem, name)
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result


def _candidate(value, ecosystem, name):
    if not isinstance(value, dict):
        return None
    version = value.get("version")
    pattern = _PYTHON_RELEASE if ecosystem == "python" else _NODE_RELEASE
    if not _text(version, 128) or not pattern.fullmatch(version):
        return None
    if any(value.get(flag) for flag in ("prerelease", "is_prerelease", "yanked")):
        return None
    result = {"evidence": "registry_candidate", "ecosystem": ecosystem, "package": name,
              "candidate_version": version, "compatibility": "unverified"}
    aliases = {"requires_python": "requires_python", "node_engine": "node", "source_url": "source"}
    for key, alias in aliases.items():
        metadata = value.get(key, value.get(alias))
        if metadata is None:
            continue
        if not _text(metadata, 512):
            return None
        if key == "source_url":
            try:
                parsed = urlsplit(metadata)
                if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                        or parsed.password is not None or parsed.fragment):
                    return None
            except ValueError:
                return None
        result[key] = metadata
    return result


def _state(state):
    state = {"requests": 0, "cache": {}} if state is None else state
    if not isinstance(state, dict):
        raise ValueError("Registry lookup state must be an object")
    with _STATE_LOCK:
        state.setdefault("requests", 0)
        state.setdefault("cache", {})
        if type(state["requests"]) is not int or state["requests"] < 0 or not isinstance(state["cache"], dict):
            raise ValueError("Registry lookup state needs a nonnegative request count and a cache object")
    return state


def _lookup(ecosystem, name, lookup, state, maximum):
    key = (ecosystem, name)
    with _STATE_LOCK:
        if key in state["cache"]:
            return state["cache"][key], False
        if state["requests"] >= maximum:
            return None, False
        state["requests"] += 1
        state["cache"][key] = None  # Also prevents duplicate in-flight dispatch.
    try:
        candidate = _candidate(lookup(ecosystem, name), ecosystem, name)
    except (ValueError, RuntimeError, OSError):
        candidate = None
    with _STATE_LOCK:
        state["cache"][key] = candidate
    return candidate, True


def _size(value):
    return len(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"))


def _append_hint(task, hint):
    current = task.get("hints", [])
    if hint in current:
        return True
    proposed = current + [hint]
    if len(proposed) > 20 or len(hint) > 2048 or _size(proposed) > MAX_HINT_BYTES:
        return False
    metadata = {key: value for key, value in task.items() if key != "files"}
    metadata["hints"] = proposed
    if _size(metadata) > MAX_METADATA_BYTES:
        return False
    task["hints"] = proposed
    return True


def add_release_evidence(task, inventory, lookup, *, offline=False, max_lookups=20, state=None):
    """Attach stable candidate data with per-task and shared request statistics.

    Pass one ``state={'requests': 0, 'cache': {}}`` through an entire batch.
    Normalized ``(ecosystem, package)`` cache keys include failed lookups.
    Offline mode uses no registry evidence. Compatibility remains unverified.
    """
    validate_task(task)
    dependencies = _dependencies(inventory)
    if type(offline) is not bool or type(max_lookups) is not int or not 0 <= max_lookups <= 100:
        raise ValueError("offline must be boolean and registry lookup limit must be an integer from 0 to 100")
    if not offline and not callable(lookup):
        raise ValueError("Registry lookup must be callable")
    state = _state(state)
    result = copy.deepcopy(task)
    included, checks = 0, 0
    for ecosystem, name in dependencies:
        if offline or ecosystem not in ("python", "node") or len(result.get("hints", [])) >= 20:
            continue
        candidate, requested = _lookup(ecosystem, name, lookup, state, max_lookups)
        checks += int(requested)
        if candidate is None:
            continue
        # Only normalized fields enter task identity; registry timestamps and
        # arbitrary response fields never enter the prompt or persisted cache.
        hint = json.dumps(candidate, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        if _append_hint(result, hint):
            included += 1
    result["id"] = task_id(result)
    validate_task(result)
    return result, {"dependency_count": len(dependencies), "version_evidence_count": included,
                    "unverified_count": len(dependencies) - included, "registry_checks": checks,
                    "registry_checks_total": state["requests"], "offline": offline}
