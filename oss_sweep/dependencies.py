"""Static dependency planning and bounded, optional registry metadata.

No resolver, project code, installer, lockfile generator or package manager is
run. Constraints and environment markers are recorded without evaluating them.
"""

import configparser
from http.client import HTTPException
import json
from pathlib import PurePosixPath
import re
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .tasks import MAX_HINT_BYTES, MAX_METADATA_BYTES, prepare_task, safe_source_path, task_id, validate_task, validate_target


MAX_REGISTRY_BYTES = 1024 * 1024
MAX_PYPI_BYTES = 8 * 1024 * 1024
MAX_DEPENDENCIES = 500
_PYTHON_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?\Z")
_REQ_START = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(.*)\Z")
_NODE_NAME = re.compile(r"(?:@[A-Za-z0-9][A-Za-z0-9._-]*/)?[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def normalize_python_name(name: str) -> str:
    if not isinstance(name, str) or len(name) > 200 or not _PYTHON_NAME.fullmatch(name):
        raise ValueError("Supply a valid Python distribution name")
    return re.sub(r"[-_.]+", "-", name).lower()


def _text(value, maximum):
    return isinstance(value, str) and len(value) <= maximum and not any(ord(char) < 32 or ord(char) == 127 for char in value)


def dependency_inventory(files: list[dict]) -> dict:
    """Inventory supported declarations without following includes or URLs."""
    if not isinstance(files, list) or len(files) > 100:
        raise ValueError("Dependency inventory needs at most 100 source files")
    dependencies, notes, seen, ecosystems = [], [], set(), set()
    total = 0

    def note(message):
        if message not in notes and len(notes) < 20:
            notes.append(message[:512])

    def add(name, specifier, ecosystem, manifest, scope):
        if len(dependencies) >= MAX_DEPENDENCIES:
            note("Dependency inventory was limited to 500 declarations; inspect manifests for additional entries.")
            return
        if not _text(specifier, 512) or not _text(scope, 128):
            note(f"Ignored unsupported or excessive dependency metadata in {manifest}.")
            return
        key = (name, specifier, ecosystem, manifest, scope)
        if key not in seen:
            seen.add(key)
            dependencies.append(dict(zip(("name", "specifier", "ecosystem", "manifest", "scope"), key)))

    def requirement(declaration, manifest, scope):
        if not _text(declaration, 2048):
            note(f"Ignored malformed dependency declarations in {manifest}.")
            return
        declaration = re.split(r"\s+#", declaration.strip(), maxsplit=1)[0].strip()
        declaration = re.split(r"\s+--hash(?:=|\s+)", declaration, maxsplit=1)[0].rstrip("\\").strip()
        if not declaration or declaration.startswith("#"):
            return
        if declaration.startswith(("-", ".", "/", "\\")) or "@" in declaration or "://" in declaration or "${" in declaration:
            note("Requirements includes, options, local paths and direct URLs were ignored; no nested files or URLs were followed.")
            return
        match = _REQ_START.fullmatch(declaration)
        if not match:
            note(f"Ignored unsupported dependency syntax in {manifest}.")
            return
        name, remainder = match.groups()
        remainder, syntax = remainder.strip(), remainder.strip()
        if syntax.startswith("["):
            extra = re.match(r"\[[A-Za-z0-9_.\-,\s]+\]", syntax)
            if not extra:
                note(f"Ignored unsupported dependency extras in {manifest}.")
                return
            syntax = syntax[extra.end():].strip()
        if syntax and syntax[0] not in "<>=!~(;":
            note(f"Ignored unsupported dependency syntax in {manifest}.")
            return
        try:
            name = normalize_python_name(name)
        except ValueError:
            note(f"Ignored invalid distribution names in {manifest}.")
            return
        add(name, remainder, "python", manifest, scope)

    def requirement_list(value, manifest, scope):
        if not isinstance(value, list):
            note(f"Expected dependency-string arrays in {manifest}; no dynamic metadata was evaluated.")
            return
        for item in value:
            requirement(item, manifest, scope)

    def pyproject(text, manifest):
        ecosystems.add("python")
        try:
            data = tomllib.loads(text)
            project, build = data.get("project", {}), data.get("build-system", {})
            if not isinstance(project, dict) or not isinstance(build, dict):
                raise ValueError("Expected tables")
            if "dependencies" in project:
                requirement_list(project["dependencies"], manifest, "runtime")
            optional = project.get("optional-dependencies", {})
            groups = data.get("dependency-groups", {})
            if not isinstance(optional, dict) or not isinstance(groups, dict):
                raise ValueError("Expected dependency groups")
            for group, declarations in optional.items():
                requirement_list(declarations, manifest, "optional:" + group)
            if "requires" in build:
                requirement_list(build["requires"], manifest, "build")
            for group, declarations in groups.items():
                requirement_list(declarations, manifest, "group:" + group)
            if project.get("dynamic"):
                note(f"Dynamic metadata in {manifest} was not executed or expanded.")
            if not project and "tool" in data:
                note(f"Tool-specific dependency tables in {manifest} were not expanded; use the project's own manager.")
        except (ValueError, RecursionError):
            note(f"Malformed or unsupported pyproject metadata in {manifest}; inspect the source.")

    def setup_cfg(text, manifest):
        ecosystems.add("python")
        parser = configparser.RawConfigParser(interpolation=None)
        try:
            parser.read_string(text)
            for key, scope in (("install_requires", "runtime"), ("setup_requires", "build"), ("tests_require", "test")):
                if parser.has_option("options", key):
                    for line in parser.get("options", key, raw=True).splitlines():
                        requirement(line, manifest, scope)
            if parser.has_section("options.extras_require"):
                for group, value in parser.items("options.extras_require", raw=True):
                    for line in value.splitlines():
                        requirement(line, manifest, "optional:" + group)
        except (configparser.Error, ValueError, RecursionError):
            note(f"Malformed setup.cfg metadata in {manifest}; inspect the source.")

    def json_manifest(text, manifest, unity=False):
        ecosystem = "unity" if unity else "node"
        ecosystems.add(ecosystem)
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("Expected object")
            scopes = ("dependencies",) if unity else ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
            for scope in scopes:
                declarations = data.get(scope, {})
                if not isinstance(declarations, dict):
                    raise ValueError("Expected dependency object")
                for name, specifier in declarations.items():
                    valid = _PYTHON_NAME.fullmatch(name) if unity else _NODE_NAME.fullmatch(name)
                    if not valid or len(name) > 200 or not _text(specifier, 512):
                        note(f"Ignored invalid dependency metadata in {manifest}.")
                        continue
                    if ":" in specifier or "/" in specifier or specifier.startswith("git@"):
                        note("Nonregistry Node/Unity references were not resolved or fetched; inspect the original manifest.")
                        continue
                    add(name.lower(), specifier, ecosystem, manifest, scope)
        except (ValueError, RecursionError):
            note(f"Malformed or unsupported JSON dependency manifest in {manifest}; inspect the source.")

    for file in files:
        if not isinstance(file, dict) or not safe_source_path(file.get("path")) or not isinstance(file.get("content"), str):
            raise ValueError("Dependency inventory needs safe paths and source text")
        path, text = file["path"], file["content"]
        try:
            total += len(text.encode("utf-8")) + len(path.encode("utf-8"))
        except UnicodeError:
            raise ValueError("Dependency inventory contains invalid Unicode") from None
        if total > 1000000 or "\0" in text:
            raise ValueError("Dependency inventory exceeds its bounded source allowance")
        lower, name = path.lower(), PurePosixPath(path.lower()).name
        if name == "pyproject.toml":
            pyproject(text, path)
        elif name == "setup.cfg":
            setup_cfg(text, path)
        elif (name.startswith("requirements") or lower.startswith("requirements/")) and name.endswith(".txt"):
            ecosystems.add("python")
            pending = ""
            for line in text.splitlines():
                line = line.rstrip()
                if line.endswith("\\"):
                    pending += line[:-1] + " "
                    continue
                requirement(pending + line, path, "requirements")
                pending = ""
            if pending:
                note(f"Unterminated requirements continuation in {path} was ignored; inspect the source.")
        elif name == "package.json":
            json_manifest(text, path)
        elif lower == "packages/manifest.json":
            json_manifest(text, path, unity=True)
        elif name == "setup.py":
            ecosystems.add("python")
            note("setup.py was not executed or parsed; dynamic dependencies need the project's own packaging tools.")
    if len(notes) == 20:
        notes.pop()
    note("Static inventory only: no registry metadata was queried, environment markers were not evaluated, and compatibility was not resolved.")
    return {"ecosystems": sorted(ecosystems), "dependencies": dependencies, "notes": notes}


def _filters(packages):
    if packages is None:
        return []
    if not isinstance(packages, list) or len(packages) > 50:
        raise ValueError("Supply at most 50 dependency package filters")
    result = []
    aliases = {"python": "python", "pypi": "python", "node": "node", "npm": "node", "unity": "unity"}
    for item in packages:
        if not isinstance(item, str) or not item or len(item) > 220:
            raise ValueError("Invalid dependency package filter")
        ecosystem, name = None, item
        if ":" in item:
            prefix, name = item.split(":", 1)
            ecosystem = aliases.get(prefix.lower())
            if ecosystem is None:
                raise ValueError("Unknown package-filter ecosystem")
        if not _NODE_NAME.fullmatch(name) or len(name) > 200:
            raise ValueError("Invalid dependency package filter")
        result.append((ecosystem, name))
    return result


def _matches(dependency, filters):
    for ecosystem, name in filters:
        if ecosystem is not None and ecosystem != dependency["ecosystem"]:
            continue
        if dependency["ecosystem"] == "python":
            if _PYTHON_NAME.fullmatch(name) and normalize_python_name(name) == dependency["name"]:
                return True
        elif name.lower() == dependency["name"].lower():
            return True
    return not filters


def _add_hint(task, hint):
    hints = task["hints"] + [hint]
    metadata = {key: value for key, value in task.items() if key != "files"}
    metadata["hints"] = hints
    if (len(hint) <= 2048 and len(hints) <= 20
            and len(json.dumps(hints, ensure_ascii=True, separators=(",", ":"))) <= MAX_HINT_BYTES
            and len(json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))) <= MAX_METADATA_BYTES):
        task["hints"] = hints
        return True
    return False


def prepare_dependency_task(client, repo, limits, packages=None, target_python="", objective="", *, base_branch=None) -> dict:
    """Prepare a static campaign; the caller may separately attach registry evidence."""
    filters = _filters(packages)
    validate_target("dependency-upgrade", target_python)
    if not isinstance(objective, str) or len(objective) > 2000:
        raise ValueError("Additional dependency objective must be at most 2000 characters")
    focus = ", ".join((ecosystem + ":" if ecosystem else "") + name for ecosystem, name in filters)
    if len(focus) > 1000:
        raise ValueError("Package filters exceed the bounded objective allowance")
    goal = ("Propose small upgrades of " + ("only these declared dependencies: " + focus if focus else "declared project dependencies")
            + " to stable releases compatible with the project's runtime and API constraints. Preserve each existing dependency's major version and the project's minimum Python version unless explicitly authorized otherwise. "
            + (f"For Python dependencies, retain compatibility with Python {target_python}. " if target_python else "")
            + "Use recorded registry/version evidence and upgrade notes. Never guess target versions: when evidence is insufficient, return an empty diff and identify what must be checked. "
              "Regenerate lockfiles with the project's established package manager in an isolated validation runner. "
              "Preserve supported platforms and behavior; propose downstream regression/import/build checks and report them as unrun. "
              "Do not execute setup.py, install packages or mutate the target repository during planning.")
    if objective.strip():
        goal += " Additional goal: " + objective.strip()
    task = prepare_task(client, repo, "dependency-upgrade", goal, target_python, [], limits, base_branch=base_branch)
    inventory = dependency_inventory(task["files"])
    selected = [dependency for dependency in inventory["dependencies"] if _matches(dependency, filters)]
    _add_hint(task, f"Static inventory: {len(inventory['dependencies'])} supported declarations across {', '.join(inventory['ecosystems']) or 'no identified ecosystems'}; {len(selected)} match this campaign. No registry lookup was performed by preparation.")
    if filters:
        _add_hint(task, "Restrict changes to these requested packages: " + focus + ". Missing declarations may be outside the bounded snapshot or use unsupported dynamic syntax.")
    # Leave hint space for the caller's separately obtained version evidence.
    chunk, shown, chunks_added = [], 0, 0
    for dependency in selected[:20]:
        trial = chunk + [dependency]
        hint = "Declared dependencies (static): " + json.dumps(trial, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        if len(hint) > 1800:
            if chunk and _add_hint(task, "Declared dependencies (static): " + json.dumps(chunk, ensure_ascii=True, sort_keys=True, separators=(",", ":"))):
                shown += len(chunk)
                chunks_added += 1
            if chunks_added >= 2:
                chunk = []
                break
            chunk = [dependency]
        else:
            chunk = trial
    if chunk and chunks_added < 2 and _add_hint(task, "Declared dependencies (static): " + json.dumps(chunk, ensure_ascii=True, sort_keys=True, separators=(",", ":"))):
        shown += len(chunk)
    if shown < len(selected):
        _add_hint(task, f"Only {shown} of {len(selected)} matching declarations fit bounded hints; inspect source manifests for the remainder.")
    for message in inventory["notes"][:3]:
        _add_hint(task, message)
    task["id"] = task_id(task)
    validate_task(task, limits["max_context_bytes"])
    return task


class RegistryError(RuntimeError):
    """Public registry metadata was unavailable or outside the supported subset."""


class PyPIError(RegistryError):
    pass


class NpmError(RegistryError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RegistryError("Registry metadata redirects are disabled.")


def _registry_json(url, label, error_type, max_bytes=MAX_REGISTRY_BYTES):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "oss-sweep/0.2"}, method="GET")
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise error_type(f"{label} returned an unexpected metadata status.")
            raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise error_type(f"{label} metadata exceeded the {max_bytes // (1024 * 1024)} MiB response limit.")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("Expected object")
        return payload
    except HTTPError as error:
        raise error_type(f"{label} metadata request failed with HTTP {error.code}; no retry was made.") from None
    except RegistryError as error:
        raise error_type(str(error)) from None
    except (URLError, OSError, TimeoutError, HTTPException):
        raise error_type(f"{label} metadata request failed; no retry was made.") from None
    except (ValueError, UnicodeError, RecursionError):
        raise error_type(f"{label} returned invalid project metadata.") from None


class PyPIClient:
    def latest(self, name: str) -> dict:
        """Return numeric stable metadata, without resolver or wheel analysis."""
        name = normalize_python_name(name)
        url = f"https://pypi.org/pypi/{name}/json"
        # The project JSON endpoint includes release history, so active projects
        # legitimately exceed the smaller npm /latest response allowance.
        payload = _registry_json(url, "PyPI", PyPIError, max_bytes=MAX_PYPI_BYTES)
        try:
            info = payload.get("info")
            if not isinstance(info, dict) or normalize_python_name(info.get("name")) != name:
                raise ValueError("Invalid name")
            version = info.get("version")
            if not isinstance(version, str) or len(version) > 128 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
                raise PyPIError("Registry latest is not an ordinary stable numeric release; no candidate was selected.")
            yanked = info.get("yanked", False)
            if type(yanked) is not bool:
                raise ValueError("Invalid yanked metadata")
            if yanked:
                raise PyPIError("Registry latest release is yanked; no candidate was selected.")
            requires_python = info.get("requires_python")
            if requires_python is not None and not _text(requires_python, 512):
                raise ValueError("Invalid Python metadata")
        except ValueError:
            raise PyPIError("PyPI returned invalid or unsupported project metadata.") from None
        return {"name": name, "version": version, "requires_python": requires_python,
                "source": url, "metadata_only": True, "compatibility": "not_verified",
                "note": "Metadata candidate only: requirement ranges, Python/ABI/platform compatibility and dependency resolution were not verified."}


class NpmClient:
    def latest(self, name: str) -> dict:
        """Read npm's latest tag; reject prereleases instead of inventing ordering."""
        if not isinstance(name, str) or len(name) > 200 or not _NODE_NAME.fullmatch(name):
            raise ValueError("Supply a valid npm package name")
        name = name.lower()
        url = f"https://registry.npmjs.org/{quote(name, safe='@')}/latest"
        payload = _registry_json(url, "npm", NpmError)
        if payload.get("name") != name:
            raise NpmError("npm returned mismatched package metadata.")
        version = payload.get("version")
        if not isinstance(version, str) or len(version) > 128 or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
            raise NpmError("npm latest is not an ordinary stable numeric release; no candidate was selected.")
        deprecated = payload.get("deprecated")
        if deprecated is not None and not isinstance(deprecated, (str, bool)):
            raise NpmError("npm returned invalid deprecation metadata.")
        if deprecated:
            raise NpmError("npm latest is marked deprecated; inspect upstream guidance before selecting a candidate.")
        engines = payload.get("engines", {})
        if not isinstance(engines, dict):
            raise NpmError("npm returned invalid runtime metadata.")
        node = engines.get("node")
        if node is not None and not _text(node, 512):
            raise NpmError("npm returned invalid Node runtime metadata.")
        return {"name": name, "version": version, "node": node, "source": url,
                "metadata_only": True, "compatibility": "not_verified",
                "note": "Metadata candidate only: dependency ranges, Node engine compatibility, peer constraints and project tests were not verified."}
