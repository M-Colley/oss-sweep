"""Parse untrusted proposals and check a narrow text-diff subset without execution."""

import json
import re

from .tasks import portable_path_set, safe_source_path

MAX_PROPOSAL_BYTES = 2 * 1024 * 1024
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?\n\Z")
_INDEX = re.compile(r"index [0-9a-fA-F]{4,64}\.\.[0-9a-fA-F]{4,64}(?: 100644)?\n\Z")
_NO_NEWLINE = "\\ No newline at end of file"


def _bounded(text):
    if not isinstance(text, str):
        raise ValueError("Expected text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError as error:
        raise ValueError("Invalid Unicode text") from error
    if size > MAX_PROPOSAL_BYTES or "\0" in text:
        raise ValueError("Text exceeds 2 MiB or contains binary data")


def parse_proposal(text: str) -> dict:
    """Keep only proposal fields; discard model-supplied validation claims."""
    _bounded(text)
    text = text.strip()
    if text.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*\n([\s\S]*?)\n```", text)
        if not match:
            raise ValueError("Expected a complete optional JSON code fence")
        text = match.group(1)
    try:
        proposal = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise ValueError("Proposal must be a JSON object") from error
    if not isinstance(proposal, dict):
        raise ValueError("Proposal must be a JSON object")
    if not isinstance(proposal.get("summary"), str) or not proposal["summary"].strip():
        raise ValueError("Proposal needs a nonempty summary")
    if not isinstance(proposal.get("unified_diff"), str):
        raise ValueError("Proposal needs a unified_diff string")
    for key in ("validation_commands", "risks"):
        if not isinstance(proposal.get(key), list) or any(not isinstance(x, str) for x in proposal[key]):
            raise ValueError(f"Proposal needs {key} as an array of strings")
    return {key: proposal[key] for key in ("summary", "unified_diff", "validation_commands", "risks")}


def _lines(text):
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _path_set(paths):
    """Reject file/directory conflicts and case aliases on portable filesystems."""
    portable_path_set(paths)


def _check(task, diff):
    entries = task.get("files") if isinstance(task, dict) else None
    if not isinstance(entries, list) or any(not isinstance(x, dict) for x in entries):
        raise ValueError("Invalid source snapshot")
    paths = [x.get("path") for x in entries]
    _path_set(paths)
    if any(not isinstance(x.get("content"), str) or "\0" in x["content"] for x in entries):
        raise ValueError("Invalid snapshot text")
    snapshot = {x["path"]: x["content"] for x in entries}
    rows, cursor, touched, additions = _lines(diff), 0, [], []
    while cursor < len(rows):
        header = re.fullmatch(r"diff --git a/(.+) b/\1\n", rows[cursor])
        if not header or not safe_source_path(header.group(1)):
            raise ValueError("Expected same-path git text diff with safe unquoted paths")
        path = header.group(1)
        if path.casefold() in {x.casefold() for x in touched}:
            raise ValueError("Duplicate or case-colliding diff section")
        if len(touched) >= 100:
            raise ValueError("Proposal exceeds the 100 changed-file limit")
        touched.append(path)
        cursor += 1
        mode = "edit"
        if cursor < len(rows) and rows[cursor] in ("new file mode 100644\n", "deleted file mode 100644\n"):
            mode = "add" if rows[cursor].startswith("new") else "delete"
            cursor += 1
        if cursor < len(rows) and _INDEX.fullmatch(rows[cursor]):
            cursor += 1
        old_path = "/dev/null" if mode == "add" else "a/" + path
        new_path = "/dev/null" if mode == "delete" else "b/" + path
        if rows[cursor:cursor + 2] != ["--- " + old_path + "\n", "+++ " + new_path + "\n"]:
            raise ValueError("Unsupported diff headers, modes, rename, or binary patch")
        cursor += 2
        if mode == "add":
            additions.append(path)
            _path_set(list(snapshot) + additions)
        elif path not in snapshot:
            raise ValueError("Existing file is absent from the bounded snapshot")
        source, output, position, hunks = _lines(snapshot.get(path, "")), [], 0, 0
        while cursor < len(rows) and rows[cursor].startswith("@@ "):
            match = _HUNK.fullmatch(rows[cursor])
            if not match:
                raise ValueError("Malformed hunk header")
            old_start, old_count, new_start, new_count = (int(x) if x is not None else 1 for x in match.groups())
            old_at = old_start - 1 if old_count else old_start
            new_at = new_start - 1 if new_count else new_start
            if old_at < position or old_at > len(source) or new_at < 0:
                raise ValueError("Overlapping or out-of-range hunk")
            if len(output) + old_at - position != new_at:
                raise ValueError("Inconsistent new-file hunk position")
            output.extend(source[position:old_at])
            old, new = [], []
            cursor += 1
            while cursor < len(rows) and rows[cursor][:1] in (" ", "+", "-"):
                row = rows[cursor]
                if not row.endswith("\n"):
                    raise ValueError("Hunk lines need LF delimiters and explicit no-newline markers")
                cursor += 1
                content = row[1:]
                if cursor < len(rows) and rows[cursor].rstrip("\n") == _NO_NEWLINE:
                    content = content[:-1]
                    cursor += 1
                if row[0] in " -":
                    old.append(content)
                if row[0] in " +":
                    new.append(content)
            if len(old) != old_count or len(new) != new_count:
                raise ValueError("Hunk line counts do not match its header")
            if source[old_at:old_at + old_count] != old:
                raise ValueError("Old hunk content does not exactly match the snapshot")
            output.extend(new)
            position, hunks = old_at + old_count, hunks + 1
        output.extend(source[position:])
        if not hunks or any(not row.endswith("\n") for row in output[:-1]):
            raise ValueError("Missing hunks or invalid no-newline placement")
        if mode == "delete" and output:
            raise ValueError("Deletion must remove all snapshot content")
    return touched


def check_diff(task: dict, diff: str) -> dict:
    """Check exact snapshot text only; never apply patches or execute commands."""
    try:
        _bounded(diff)
        if not diff.strip():
            return {"status": "no_patch", "files": [], "detail": "No patch proposed; no tests or builds run."}
        paths = _check(task, diff)
        return {"status": "matches_snapshot", "files": paths,
                "detail": "Old text matches the provided snapshot; new paths checked only against that snapshot. No patch applied, tests or builds run."}
    except (ValueError, TypeError, OverflowError) as error:
        return {"status": "invalid", "files": [], "detail": str(error)}
