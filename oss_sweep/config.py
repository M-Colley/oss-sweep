"""Local operator configuration. Repository files cannot override this policy."""

import json
import os
from pathlib import Path
import re
import stat
import tempfile
import tomllib

from .repositories import normalize_repository, normalize_repository_exclusion

DEFAULT_CONFIG = '''# Local policy; keep credentials in environment variables.
# Weekly accounting resets Monday 00:00 UTC, independently of provider resets.
[budget]
weekly_tokens = 100000
weekly_usd = "5.00"
weekly_jobs = 10

[provider]
# Manual export/import works without a model or credentials.
# To run inference: kind = "ollama", model = "<installed model name>".
# API alternative: kind = "openai", model = "<available model name>";
# base_url = "https://api.openai.com/v1", api_key_env = "OPENAI_API_KEY".
kind = "manual"
model = ""
base_url = "http://127.0.0.1:11434"
timeout_seconds = 120

[rates]
# Required, operator-supplied USD per million tokens for paid API mode.
# Set these from the selected model's current pricing before using it.
input_per_million = "0"
output_per_million = "0"

[limits]
max_files = 12
max_file_bytes = 16000
# Selected source contents and path bytes; task metadata has a separate bound.
max_context_bytes = 48000
max_output_tokens = 4096

[repositories]
exclude = []
'''


def issue_exclusions(config):
    """Validate and return the configured repository and issue-number pairs."""
    issues = config.get("issues", {})
    if not isinstance(issues, dict):
        raise ValueError("Configuration needs [issues] to be a table")
    values = issues.get("exclude", [])
    message = "issues.exclude must be an array of OWNER/REPO#NUMBER references"
    if not isinstance(values, list):
        raise ValueError(message)
    result = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError(message)
        repository, separator, number = value.strip().rpartition("#")
        if not separator or not re.fullmatch(r"[1-9][0-9]{0,18}", number):
            raise ValueError(message)
        try:
            repository = normalize_repository(repository)
        except ValueError:
            raise ValueError(message) from None
        result.add((repository, int(number)))
    return result


def load_config(path: Path) -> dict:
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    return _validate_loaded(config)


def _validate_loaded(config: dict) -> dict:
    for section in ("budget", "provider", "rates", "limits"):
        if not isinstance(config.get(section), dict):
            raise ValueError(f"Configuration needs a [{section}] table")
    repositories = config.get("repositories", {})
    if not isinstance(repositories, dict):
        raise ValueError("Configuration needs [repositories] to be a table")
    excludes = repositories.get("exclude", [])
    if not isinstance(excludes, list):
        raise ValueError("repositories.exclude must be an array of repository references or OWNER/* patterns")
    for value in excludes:
        normalize_repository_exclusion(value)
    issue_exclusions(config)
    limits = config["limits"]
    for key, maximum in (("max_files", 100), ("max_file_bytes", 100000),
                         ("max_context_bytes", 1000000), ("max_output_tokens", 32768)):
        value = limits.get(key)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"limits.{key} must be between 1 and {maximum}")
    return config


_EDITABLE = {
    "budget": {"weekly_tokens": int, "weekly_usd": str, "weekly_jobs": int},
    "provider": {"kind": str, "model": str, "base_url": str, "api_key_env": str, "timeout_seconds": int},
    "rates": {"input_per_million": str, "output_per_million": str},
    "limits": {"max_files": int, "max_file_bytes": int, "max_context_bytes": int, "max_output_tokens": int},
}
_TABLE = re.compile(r"\s*\[([A-Za-z0-9_-]+)\]\s*(?:#.*)?\Z")
_ASSIGNMENT = re.compile(r"(\s*([A-Za-z0-9_-]+)\s*=\s*)(.*)\Z")
_MAX_INT = 2**63 - 1


def _serialized_changes(changes):
    if not isinstance(changes, dict) or not changes:
        raise ValueError("Supply at least one configuration setting to update")
    serialized = {}
    for section, values in changes.items():
        if section not in _EDITABLE or not isinstance(values, dict) or not values:
            raise ValueError("Only explicit budget, provider, rates and limits settings can be configured")
        serialized[section] = {}
        for key, value in values.items():
            expected = _EDITABLE[section].get(key)
            if expected is None or type(value) is not expected:
                raise ValueError("Unsupported configuration setting or scalar type; keep credentials in environment variables")
            if expected is int:
                if not 0 <= value <= _MAX_INT:
                    raise ValueError("Integer configuration settings must be nonnegative and fit in 64 bits")
                text = str(value)
            else:
                if len(value) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                    raise ValueError("Configuration strings must be bounded text without control characters")
                if section == "provider" and key == "api_key_env" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                    raise ValueError("api_key_env must name an environment variable; never store an API key in the configuration")
                try:
                    value.encode("utf-8")
                except UnicodeError:
                    raise ValueError("Configuration strings must contain valid Unicode") from None
                text = json.dumps(value, ensure_ascii=False)
            serialized[section][key] = text
    return serialized


def _multiline_state(line, delimiter=None):
    """Track multiline strings in preserved tables so their contents cannot look like headers."""
    index = 0
    while index < len(line):
        if delimiter:
            if line.startswith(delimiter, index):
                delimiter = None
                index += 3
            elif delimiter == '"""' and line[index] == "\\":
                index += 2
            else:
                index += 1
            continue
        char = line[index]
        if char == "#":
            break
        if line.startswith('"""', index) or line.startswith("'''", index):
            delimiter = line[index:index + 3]
            index += 3
            continue
        if char in "\"'":
            quote = char
            index += 1
            while index < len(line):
                if line[index] == "\\" and quote == '"':
                    index += 2
                elif line[index] == quote:
                    index += 1
                    break
                else:
                    index += 1
            continue
        index += 1
    return delimiter


def _comment_suffix(value):
    quote, index = None, 0
    while index < len(value):
        char = value[index]
        if quote:
            if quote == '"' and char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            break
        index += 1
    before = value[:index]
    return before[len(before.rstrip(" \t")):] + value[index:]


def update_config(path: Path, changes: dict[str, dict[str, str | int]]) -> dict:
    """Atomically change requested scalar settings in explicit, flat TOML tables.

    Comments, formatting, unrelated assignments and unrelated tables are kept.
    Ambiguous or multiline assignments in a table being edited are refused;
    editing those files manually preserves the operator's original structure.
    """
    replacements = _serialized_changes(changes)
    path = Path(path)
    original = path.read_bytes()
    try:
        text = original.decode("utf-8")
        parsed = tomllib.loads(text)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("Configuration is not valid UTF-8 TOML; edit the file manually") from None
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    current, multiline = None, None
    tables, found, edits = {}, {}, {}
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        starting_multiline = multiline
        multiline = _multiline_state(body, multiline)
        if starting_multiline:
            continue
        stripped = body.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            if current in replacements:
                tables[current][1] = index
            match = _TABLE.fullmatch(body)
            current = match.group(1) if match else None
            if current in replacements:
                if current in tables:
                    raise ValueError("Repeated tables require manual configuration editing")
                tables[current] = [index, len(lines)]
                found[current] = set()
            continue
        if current not in replacements:
            continue
        match = _ASSIGNMENT.fullmatch(body)
        if not match or match.group(3).lstrip().startswith(('"""', "'''")):
            raise ValueError("Automatic configuration editing requires flat single-line assignments; edit this table manually")
        try:
            assignment = tomllib.loads(body)
            if set(assignment) != {match.group(2)}:
                raise ValueError("Not a single flat assignment")
        except (ValueError, RecursionError):
            raise ValueError("Multiline or dotted assignments require manual configuration editing") from None
        key = match.group(2)
        if key in replacements[current]:
            if key in found[current]:
                raise ValueError("Repeated assignments require manual configuration editing")
            found[current].add(key)
            ending = line[len(body):]
            edits[index] = match.group(1) + replacements[current][key] + _comment_suffix(match.group(3)) + ending
    if any(section not in tables or not isinstance(parsed.get(section), dict) for section in replacements):
        raise ValueError("Automatic editing needs an explicit flat table for each requested section; edit the file manually")
    insertions = {}
    for section, keys in replacements.items():
        start, end = tables[section]
        missing = [key for key in keys if key not in found[section]]
        if not missing:
            continue
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        insertions.setdefault(end, []).extend(f"{key} = {keys[key]}{newline}" for key in missing)
    output = []
    for index in range(len(lines) + 1):
        if index in insertions:
            if output and not output[-1].endswith(("\r", "\n")):
                output[-1] += newline
            output.extend(insertions[index])
        if index < len(lines):
            output.append(edits.get(index, lines[index]))
    candidate = "".join(output)
    try:
        result = _validate_loaded(tomllib.loads(candidate))
    except (ValueError, RecursionError):
        raise ValueError("Updated configuration would be invalid; the original file was kept") from None
    if path.read_bytes() != original:
        raise ValueError("Configuration changed during editing; retry after reviewing the file")
    descriptor, temporary = tempfile.mkstemp(prefix=".oss-sweep-config-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(candidate)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return result
