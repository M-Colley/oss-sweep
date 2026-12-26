"""Read-only classification of failing pull request checks against the base branch."""

import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timedelta
from functools import cache
from itertools import islice
from typing import NamedTuple
from urllib.parse import urlencode

from .github import GitHubError, validate_repo

MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_MESSAGE = 200
MAX_EXAMPLES = 5
FILE_PAGES = 30
CHECK_PAGES = 10
WORKFLOW_PAGES = 3
ANNOTATION_PAGES = 10
PER_PAGE = 100
TRUNCATION_LEVEL_LIMIT = 10
# Commit statuses report error. Check runs report the other conclusions.
FAILING_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "error"})
WORKFLOW_ATTENTION = ("startup_failure", "action_required")
PR_WORKFLOW_EVENTS = ("pull_request", "pull_request_target")
BASE_COMMITS = 5
PEER_PAGES = 3
MAX_PEER_PRS = 20
# GitHub deletes Actions logs after 90 days by default, so older results cannot be compared.
PEER_MAX_AGE = timedelta(days=90)
VERDICTS = (
    "added_lines",
    "also_fails_on_base",
    "unchanged_lines_only",
    "stale_pr_run",
    "only_on_pr",
    "fails_on_peer_prs",
    "workflow_fails_on_base",
    "no_baseline",
)
# Only an equivalent base result shows that the same check fails or passes. Closest first.
EQUIVALENT_MATCHES = ("exact", "matrix_variant")
MATCH_LEVELS = (*EQUIVALENT_MATCHES, "workflow")
CLASSES = ("added", "unchanged", "outside", "unknown", "generic", "notice")
GENERIC_PATHS = frozenset({"", ".github"})

_ANSI = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[@-_]"
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_REPO = r"([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100})"
_SHORT = re.compile(_REPO + r"#([0-9]{1,10})")
_URL = re.compile(r"https://github\.com/" + _REPO + r"/pull/([0-9]{1,10})/?")


class Result(NamedTuple):
    """A successful or failed check result of one commit."""

    conclusion: str
    completed_at: datetime | None


class BaseMatch(NamedTuple):
    """The closest base result for a failing check. The defaults mean that none matched."""

    level: str | None = None
    conclusion: str | None = None
    completed_at: datetime | None = None
    commit: str | None = None


def sanitize(value, limit=MAX_MESSAGE):
    """Strip ANSI escapes and control characters, collapse spaces and cap the length."""
    if not isinstance(value, str):
        return ""
    text = _ANSI.sub("", value)
    text = "".join(
        " " if char.isspace() else char
        for char in text
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def parse_pr_reference(reference):
    """Return (owner/repo, number) for OWNER/REPO#N or a github.com pull request URL."""
    text = reference.strip() if isinstance(reference, str) else ""
    match = _SHORT.fullmatch(text) or _URL.fullmatch(text)
    if not match:
        raise ValueError(
            f"Not a pull request reference: {sanitize(str(reference), 80)!r}. "
            "Use OWNER/REPO#N or https://github.com/OWNER/REPO/pull/N."
        )
    repo, number = validate_repo(match.group(1)), int(match.group(2))
    if number < 1:
        raise ValueError("The pull request number must be positive.")
    return repo, number


def added_lines(patch):
    """Return the set of new-file line numbers added by a unified diff patch."""
    added, line_no = set(), None
    for line in patch.split("\n"):
        header = _HUNK.match(line)
        if header:
            line_no = int(header.group(1))
        elif line_no is None or line.startswith("\\"):
            continue
        elif line.startswith("+"):
            added.add(line_no)
            line_no += 1
        elif not line.startswith("-"):
            line_no += 1
    return added


def gh_fetch(path, params):
    """GET one GitHub API path with the active github.com gh credential."""
    query = urlencode(params)
    command = [
        "gh",
        "api",
        "--hostname",
        "github.com",
        path + ("?" + query if query else ""),
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            timeout=30,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat"},
        )
    except FileNotFoundError:
        raise GitHubError(
            "Install GitHub CLI and sign in to github.com with gh auth login."
        ) from None
    except subprocess.TimeoutExpired:
        raise GitHubError("A GitHub request timed out. Retry the command.") from None
    except OSError:
        raise GitHubError("GitHub CLI could not start.") from None
    if len(result.stdout) > MAX_OUTPUT_BYTES:
        raise GitHubError("GitHub returned an oversized response.")
    if result.returncode:
        stderr = (result.stderr or b"")[:4096].decode("utf-8", "replace")
        if re.search(r"\bHTTP 404\b", stderr):
            raise GitHubError(
                f"GitHub returned 404 for {sanitize(path, 120)}. Check the reference and your access to the repository."
            )
        if re.search(r"\bHTTP (401|403)\b|auth|rate limit", stderr, re.IGNORECASE):
            raise GitHubError(
                "GitHub refused the request. Run gh auth status --hostname github.com, or wait for the rate limit to reset."
            )
        raise GitHubError(
            "GitHub CLI could not read check data. Check gh auth status and GitHub availability."
        )
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError, RecursionError):
        raise GitHubError("GitHub returned malformed JSON.") from None


def _memoize(fetch):
    """Return a fetch that sends each distinct request once. Errors are not kept."""

    @cache
    def read(path, params):
        return fetch(path, dict(params))

    return lambda path, params: read(path, tuple(sorted(params.items())))


def _iter_pages(fetch, path, params, key, max_pages, warnings):
    """Yield list items across pages. Stop at a short page or at the page cap."""
    for page in range(1, max_pages + 1):
        data = fetch(path, {**params, "per_page": PER_PAGE, "page": page})
        batch = data.get(key) if isinstance(data, dict) and key else data
        if not isinstance(batch, list):
            raise GitHubError(
                f"GitHub returned an unexpected response for {sanitize(path, 120)}."
            )
        batch = [item for item in batch if isinstance(item, dict)]
        yield from batch
        if len(batch) < PER_PAGE:
            return
    warnings.append(
        f"Stopped after {max_pages} pages of {sanitize(path, 120)}; later items were not read."
    )


def _pages(*args):
    return list(_iter_pages(*args))


def _check_runs(fetch, repo, sha, warnings):
    path = f"repos/{repo}/commits/{sha}/check-runs"
    return _pages(
        fetch, path, {"filter": "latest"}, "check_runs", CHECK_PAGES, warnings
    )


def _statuses(fetch, repo, sha, warnings):
    """Read commit statuses in the shape of check runs, so that one code path serves both."""
    path = f"repos/{repo}/commits/{sha}/status"
    return [
        {
            "name": item.get("context"),
            "status": "queued" if item.get("state") == "pending" else "completed",
            "conclusion": item.get("state"),
            "html_url": item.get("target_url"),
            "completed_at": item.get("updated_at"),
        }
        for item in _pages(fetch, path, {}, "statuses", CHECK_PAGES, warnings)
    ]


def _time(value):
    """Parse a GitHub timestamp. Return None if it is malformed or has no time zone."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def _format_time(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def _diff(fetch, repo, number, warnings):
    changed, unknown = {}, set()
    for entry in _pages(
        fetch, f"repos/{repo}/pulls/{number}/files", {}, None, FILE_PAGES, warnings
    ):
        name = entry.get("filename")
        if not isinstance(name, str):
            continue
        patch = entry.get("patch")
        if isinstance(patch, str) and patch:
            changed[name] = added_lines(patch)
        else:
            unknown.add(name)
    return changed, unknown


def _completed(runs, conclusions):
    """Select the completed runs with a name and one of the given conclusions."""
    return [
        run
        for run in runs
        if run.get("status") == "completed"
        and isinstance(run.get("name"), str)
        and isinstance(run.get("conclusion"), str)
        and run["conclusion"] in conclusions
    ]


def classify_annotation(annotation, changed, unknown):
    """Return added, unchanged, outside, unknown, generic or notice for one annotation.

    Generic (job-level) and notice annotations are counted but are never evidence.
    """
    if annotation.get("annotation_level") == "notice":
        return "notice"
    path = annotation.get("path")
    if not isinstance(path, str) or path in GENERIC_PATHS:
        return "generic"
    if path in unknown:
        return "unknown"
    if path not in changed:
        return "outside"
    start, end = annotation.get("start_line"), annotation.get("end_line")
    start = start if type(start) is int and start > 0 else end
    end = end if type(end) is int and end > 0 else start
    if type(start) is not int or start < 1:
        return "unknown"
    if end < start:
        start, end = end, start
    return (
        "added" if any(start <= line <= end for line in changed[path]) else "unchanged"
    )


def _possibly_truncated(run, annotations):
    app = run.get("app")
    if not isinstance(app, dict) or app.get("slug") != "github-actions":
        return False
    return any(
        sum(1 for item in annotations if item.get("annotation_level") == level)
        >= TRUNCATION_LEVEL_LIMIT
        for level in ("warning", "failure")
    )


def _verdict(counts, evidence, truncated, completed_at, base, peers):
    """First match wins. evidence lists (class, level) of non-generic warning or failure annotations.

    peers is None unless the check was compared with other pull requests.
    """
    equivalent = base.level in EQUIVALENT_MATCHES
    failed_on_base = base.conclusion in FAILING_CONCLUSIONS
    if counts["added"]:
        return "added_lines"
    if equivalent and failed_on_base:
        return "also_fails_on_base"
    if (
        evidence
        and not truncated
        and all(
            level == "warning" and cls in ("unchanged", "outside")
            for cls, level in evidence
        )
        and any(cls == "unchanged" for cls, _ in evidence)
    ):
        return "unchanged_lines_only"
    if equivalent and base.conclusion == "success":
        if completed_at and base.completed_at and base.completed_at > completed_at:
            return "stale_pr_run"
        return "only_on_pr"
    # A single failing peer can fail for a reason of its own.
    if peers and len(peers["failing"]) > max(1, len(peers["passing"])):
        return "fails_on_peer_prs"
    if failed_on_base:
        return "workflow_fails_on_base"
    return "no_baseline"


def _examples(annotations, changed, unknown):
    examples = []
    for item in annotations:
        if len(examples) == MAX_EXAMPLES:
            break
        if classify_annotation(item, changed, unknown) == "added":
            line = (
                item.get("start_line")
                if type(item.get("start_line")) is int
                else item.get("end_line")
            )
            examples.append(
                {
                    "path": sanitize(item.get("path"), MAX_MESSAGE),
                    "line": line if type(line) is int else None,
                    "message": sanitize(item.get("message")),
                }
            )
    return examples


_GROUP = re.compile(r" \([^()]*\)$")
_R_VERSION = re.compile(r"(?:[Rr][- ])?(devel|release|oldrel(?:[-/]\d+)?)")


def _stem(name):
    return _GROUP.sub("", name, count=1)


def _workflow(name):
    return name.split(" / ", 1)[0] if " / " in name else None


def _r_version(name):
    """Return the R version in the trailing parentheses of a check name.

    Return "" for a name without parentheses, and None if they state no R version.
    """
    group = _GROUP.search(name)
    if not group:
        return ""
    for token in group[0].strip(" ()").split(","):
        version = _R_VERSION.fullmatch(token.strip())
        if version:
            return version[1]
    return None


def _match_level(name, other):
    """Return how closely a base check name matches a pull request check name, or None.

    A result for another R version is not equivalent. A name without a suffix can run
    any version: easystats runs R-devel in a base job named only "ubuntu-latest".
    """
    if other == name:
        return "exact"
    if _stem(other) == _stem(name):
        versions = {_r_version(name), _r_version(other)}
        same = len(versions) == 1 or None in versions
        return "matrix_variant" if same else "workflow"
    workflow = _workflow(name)
    return "workflow" if workflow is not None and _workflow(other) == workflow else None


def _pick(results):
    """Return the latest failure, or the latest success if no result failed."""
    failed = [result for result in results if result.conclusion != "success"]
    return max(
        failed or results,
        key=lambda result: (
            result.completed_at.timestamp() if result.completed_at else 0
        ),
    )


def _match_run(name, results, sha):
    """Return the closest match among the base results of one commit, or None."""
    matches = {}
    for other, found in results.items():
        matches.setdefault(_match_level(name, other), []).extend(found)
    for level in MATCH_LEVELS:
        if level in matches:
            return BaseMatch(level, *_pick(matches[level]), sha)
    return None


def _results(runs):
    """Map each name to its results. Only a success or a failure is evidence."""
    results = {}
    for run in _completed(runs, FAILING_CONCLUSIONS | {"success"}):
        result = Result(run["conclusion"], _time(run.get("completed_at")))
        results.setdefault(run["name"], []).append(result)
    return results


def _base_lookup(fetch, repo, base_ref, run_names, contexts, warnings):
    """Walk the latest base commits. Return (tip sha, run matches, status matches).

    Both map a name to its BaseMatch. An equivalent match ends the walk for that check.
    A workflow match is a fallback while older commits are read.
    """
    commits = fetch(
        f"repos/{repo}/commits", {"sha": base_ref, "per_page": BASE_COMMITS}
    )
    if not isinstance(commits, list):
        raise GitHubError(f"GitHub returned an unexpected commit list for {repo}.")
    shas = [
        c["sha"]
        for c in commits
        if isinstance(c, dict)
        and isinstance(c.get("sha"), str)
        and _SHA.fullmatch(c["sha"])
    ][:BASE_COMMITS]
    run_found, status_found = {}, {}
    for sha in shas:
        todo_runs = [
            n
            for n in run_names
            if run_found.get(n, BaseMatch()).level not in EQUIVALENT_MATCHES
        ]
        todo_status = [c for c in contexts if c not in status_found]
        if not todo_runs and not todo_status:
            break
        if todo_runs:
            results = _results(_check_runs(fetch, repo, sha, warnings))
            for name in todo_runs:
                found = _match_run(name, results, sha)
                if found and (name not in run_found or found.level != "workflow"):
                    run_found[name] = found
        if todo_status:
            results = _results(_statuses(fetch, repo, sha, warnings))
            for context in todo_status:
                if context in results:
                    result = _pick(results[context])
                    status_found[context] = BaseMatch("exact", *result, sha)
    return (shas[0] if shas else None), run_found, status_found


def _login(pull):
    user = pull.get("user")
    return user.get("login") if isinstance(user, dict) else None


def _peer_prs(fetch, repo, pr, limit, warnings):
    """Return (number, head sha) of the latest pull requests by other authors.

    A pull request with the same head commit has the same check runs, so it is skipped.
    """
    params = {"state": "all", "sort": "created", "direction": "desc"}
    pulls = _iter_pages(
        fetch, f"repos/{repo}/pulls", params, None, PEER_PAGES, warnings
    )
    peers = (
        (pull["number"], pull["head"]["sha"])
        for pull in pulls
        if _login(pull) not in (None, _login(pr))
        and type(pull.get("number")) is int
        and isinstance(pull.get("head"), dict)
        and isinstance(pull["head"].get("sha"), str)
        and _SHA.fullmatch(pull["head"]["sha"])
        and pull["head"]["sha"] != pr["head"]["sha"]
    )
    return list(islice(peers, limit))


def _peer_results(fetch, repo, pr, limit, runs, read, warnings):
    """Compare failing checks with the latest pull requests by other authors.

    Map each name to the numbers of the pull requests on which it failed and passed.
    This is extra evidence, so a GitHub error only adds a warning.
    """
    if not limit or not runs:
        return {}
    failed_at = {run["name"]: _time(run.get("completed_at")) for run in runs}
    peers = {name: {"failing": [], "passing": []} for name in failed_at}
    try:
        for number, sha in _peer_prs(fetch, repo, pr, limit, warnings):
            results = _results(read(fetch, repo, sha, warnings))
            for name, completed_at in failed_at.items():
                comparable = [
                    result
                    for result in results.get(name, ())
                    if completed_at
                    and result.completed_at
                    and abs(result.completed_at - completed_at) <= PEER_MAX_AGE
                ]
                if comparable:
                    passed = _pick(comparable).conclusion == "success"
                    peers[name]["passing" if passed else "failing"].append(number)
    except GitHubError as error:
        warnings.append(
            f"Could not compare with other pull requests: {sanitize(str(error), 400)}"
        )
        return {}
    return peers


def _workflow_matches_head(run, head):
    head_repo, run_repo = head.get("repo"), run.get("head_repository")
    repo_id = head_repo.get("id") if isinstance(head_repo, dict) else None
    branch = head.get("ref")
    return (
        type(repo_id) is int
        and repo_id > 0
        and isinstance(run_repo, dict)
        and run_repo.get("id") == repo_id
        and isinstance(branch, str)
        and bool(branch)
        and run.get("head_branch") == branch
    )


def _has_unique_workflow_head(fetch, repo, number, head, warnings):
    # PRs to different base branches can share a fork branch and commit.
    owner = head["repo"].get("owner")
    login = owner.get("login") if isinstance(owner, dict) else None
    if not isinstance(login, str) or not login:
        warnings.append(
            "Could not associate unlinked workflow runs because the PR head owner is unavailable."
        )
        return False
    page_warnings = []
    try:
        pulls = _pages(
            fetch,
            f"repos/{repo}/pulls",
            {"head": f"{login}:{head['ref']}", "state": "all"},
            None,
            WORKFLOW_PAGES,
            page_warnings,
        )
    except GitHubError as error:
        warnings.append(
            f"Could not associate unlinked workflow runs: {sanitize(str(error), 400)}"
        )
        return False
    warnings.extend(page_warnings)
    matches = {
        pr["number"]
        for pr in pulls
        if type(pr.get("number")) is int
        and isinstance(pr.get("head"), dict)
        and pr["head"].get("sha") == head["sha"]
    }
    if matches == {number} and not page_warnings:
        return True
    warnings.append(
        "Could not associate unlinked workflow runs with a unique PR. Check for a shared PR head."
    )
    return False


def _workflow_order(run):
    attempt = run.get("run_attempt")
    return run["id"], attempt if type(attempt) is int else 0


def _workflow_attention(fetch, repo, number, pr, warnings):
    head = pr["head"]
    try:
        runs = _pages(
            fetch,
            f"repos/{repo}/actions/runs",
            {"head_sha": head["sha"]},
            "workflow_runs",
            WORKFLOW_PAGES,
            warnings,
        )
    except GitHubError as error:
        warnings.append(f"Could not read workflow runs: {sanitize(str(error), 400)}")
        return []

    if not any(run.get("conclusion") in WORKFLOW_ATTENTION for run in runs):
        return []

    candidates = []
    links_by_run = {}
    for run in runs:
        run_id, workflow_id = run.get("id"), run.get("workflow_id")
        associated_prs = run.get("pull_requests")
        if (
            type(run_id) is not int
            or run_id < 1
            or type(workflow_id) is not int
            or workflow_id < 1
            or run.get("event") not in PR_WORKFLOW_EVENTS
            or run.get("head_sha") != head["sha"]
            or not isinstance(associated_prs, list)
        ):
            continue
        candidates.append(run)
        if associated_prs:
            links_by_run.setdefault(run_id, []).extend(associated_prs)

    latest = {}
    unique_head = None
    pr_created = pr.get("created_at")
    for run in candidates:
        associated_prs = links_by_run.get(run["id"])
        if associated_prs:
            if not any(
                isinstance(link, dict) and link.get("number") == number
                for link in associated_prs
            ):
                continue
        else:
            run_created = run.get("created_at")
            if (
                not isinstance(pr_created, str)
                or not isinstance(run_created, str)
                or run_created < pr_created
                or not _workflow_matches_head(run, head)
            ):
                continue
            if unique_head is None:
                unique_head = _has_unique_workflow_head(
                    fetch, repo, number, head, warnings
                )
            if not unique_head:
                continue
        key = (run["workflow_id"], run["event"])
        if key not in latest or _workflow_order(run) > _workflow_order(latest[key]):
            latest[key] = run

    return [
        {
            "name": sanitize(run.get("name")) or f"Workflow {run['workflow_id']}",
            "conclusion": run["conclusion"],
            "url": f"https://github.com/{repo}/actions/runs/{run['id']}",
        }
        for run in sorted(latest.values(), key=lambda item: item["id"], reverse=True)
        if run.get("status") == "completed"
        and run.get("conclusion") in WORKFLOW_ATTENTION
    ]


def triage_pr(repo, number, fetch, *, peer_prs=0, shared_fetch=None):
    """Classify failing checks and report workflow startup or approval issues.

    Checks without an equivalent base result are compared with the latest peer_prs pull
    requests by other authors. shared_fetch reads what pull requests of one repository
    have in common. Pass a memoized one to triage several of them. It defaults to fetch.
    """
    shared_fetch = shared_fetch or fetch
    warnings = []
    pr = fetch(f"repos/{repo}/pulls/{number}", {})
    head_metadata = pr.get("head") if isinstance(pr, dict) else None
    base_metadata = pr.get("base") if isinstance(pr, dict) else None
    head = head_metadata.get("sha") if isinstance(head_metadata, dict) else None
    base_ref = base_metadata.get("ref") if isinstance(base_metadata, dict) else None
    if (
        not isinstance(head, str)
        or not _SHA.fullmatch(head)
        or not isinstance(base_ref, str)
        or not base_ref
    ):
        raise GitHubError(
            f"GitHub returned an unexpected pull request for {repo}#{number}."
        )
    changed, unknown = _diff(fetch, repo, number, warnings)
    head_runs = _check_runs(fetch, repo, head, warnings)
    failing_runs = _completed(head_runs, FAILING_CONCLUSIONS)
    head_statuses = _statuses(fetch, repo, head, warnings)
    failing_statuses = _completed(head_statuses, FAILING_CONCLUSIONS)
    base_sha, run_base, status_base = _base_lookup(
        shared_fetch,
        repo,
        base_ref,
        [run["name"] for run in failing_runs],
        [run["name"] for run in failing_statuses],
        warnings,
    )
    failing = []
    for kind, runs, matches, read in (
        ("check_run", failing_runs, run_base, _check_runs),
        ("status", failing_statuses, status_base, _statuses),
    ):
        unmatched = [
            run
            for run in runs
            if matches.get(run["name"], BaseMatch()).level not in EQUIVALENT_MATCHES
        ]
        peer_results = _peer_results(
            shared_fetch, repo, pr, peer_prs, unmatched, read, warnings
        )
        for run in runs:
            annotations = []
            if type(run.get("id")) is int:
                annotations = _pages(
                    fetch,
                    f"repos/{repo}/check-runs/{run['id']}/annotations",
                    {},
                    None,
                    ANNOTATION_PAGES,
                    warnings,
                )
            counts = dict.fromkeys(CLASSES, 0)
            evidence = []
            for item in annotations:
                annotation_class = classify_annotation(item, changed, unknown)
                counts[annotation_class] += 1
                if annotation_class not in ("notice", "generic"):
                    evidence.append((annotation_class, item.get("annotation_level")))
            truncated = _possibly_truncated(run, annotations)
            completed_at = _time(run.get("completed_at"))
            base = matches.get(run["name"], BaseMatch())
            peers = peer_results.get(run["name"])
            failing.append(
                {
                    "name": sanitize(run["name"]),
                    "kind": kind,
                    "conclusion": run["conclusion"],
                    "url": sanitize(run.get("html_url"), 500),
                    "completed_at": _format_time(completed_at),
                    "base_match": base.level,
                    "base_conclusion": base.conclusion,
                    "base_commit": base.commit,
                    "base_completed_at": _format_time(base.completed_at),
                    "annotations": counts,
                    "possibly_truncated": truncated,
                    "examples": _examples(annotations, changed, unknown),
                    "verdict": _verdict(
                        counts, evidence, truncated, completed_at, base, peers
                    ),
                    **({"peers": peers} if peers else {}),
                }
            )
    failing.sort(key=lambda entry: (entry["kind"], entry["name"]))
    pending_runs = sum(run.get("status") != "completed" for run in head_runs)
    pending_contexts = {
        status["name"].casefold()
        for status in head_statuses
        if status["status"] == "queued" and isinstance(status["name"], str)
    }
    report = {
        "pr": sanitize(pr.get("html_url"), 500)
        or f"https://github.com/{repo}/pull/{number}",
        "head": head,
        "base": {"ref": sanitize(base_ref), "sha": base_sha},
        "pending": pending_runs + len(pending_contexts),
        "failing": failing,
        "workflow_attention": _workflow_attention(fetch, repo, number, pr, warnings),
        "summary": {
            verdict: sum(1 for entry in failing if entry["verdict"] == verdict)
            for verdict in VERDICTS
        },
    }
    if warnings:
        # Check runs and statuses repeat the search for peers and its warnings.
        report["warnings"] = list(dict.fromkeys(warnings))
    return report


def triage(references, fetch=None, *, peer_prs=0):
    """Parse references, then classify each pull request. Calls GitHub with GET only.

    A GitHub error on one pull request becomes an error entry for that pull request.
    Pull requests of one repository share the responses for its base commits and peers.
    """
    if type(peer_prs) is not int or not 0 <= peer_prs <= MAX_PEER_PRS:
        raise ValueError(f"--peer-prs must be between 0 and {MAX_PEER_PRS}")
    parsed = [parse_pr_reference(reference) for reference in references]
    fetch = fetch or gh_fetch
    shared_fetch = _memoize(fetch)
    reports = []
    for repo, number in parsed:
        try:
            reports.append(
                triage_pr(
                    repo, number, fetch, peer_prs=peer_prs, shared_fetch=shared_fetch
                )
            )
        except GitHubError as error:
            reports.append(
                {"pr": f"{repo}#{number}", "error": sanitize(str(error), 400)}
            )
    return {"status": "ci_triage", "reports": reports}
