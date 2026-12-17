"""Monitor authored GitHub pull requests and persist local intervention alerts."""

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from .github import GitHubError, validate_repo


_PR_PAGE_SIZE = 50
_DISCUSSION_PAGE_SIZE = 20
_MAX_DISCUSSION_REQUESTS = 40
_DISCUSSION_AGE = timedelta(days=14)
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_SHA = re.compile(r"[a-fA-F0-9]{40}")
_MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}

_DISCUSSION = """
  pageInfo { hasPreviousPage startCursor }
  nodes {
    __typename
    ... on IssueComment {
      id createdAt viewerDidAuthor authorAssociation isMinimized
      author { __typename }
    }
    ... on PullRequestReview {
      id submittedAt viewerDidAuthor authorAssociation isMinimized state
      author { __typename }
    }
  }
"""
_INVENTORY = (
    """
query ($after: String, $size: Int!, $discussionSize: Int!, $since: DateTime!) {
  viewer {
    login
    pullRequests(first: $size, after: $after, states: [OPEN],
                 orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number isDraft mergeable reviewDecision headRefOid
        repository { nameWithOwner }
        commits(last: 1) {
          nodes { commit { oid statusCheckRollup { state } } }
        }
        timelineItems(last: $discussionSize, since: $since,
                      itemTypes: [ISSUE_COMMENT, PULL_REQUEST_REVIEW]) {
"""
    + _DISCUSSION
    + """
        }
      }
    }
  }
}
"""
)
_MORE_DISCUSSION = (
    """
query ($id: ID!, $before: String!, $size: Int!, $since: DateTime!) {
  node(id: $id) {
    ... on PullRequest {
      timelineItems(last: $size, before: $before, since: $since,
                    itemTypes: [ISSUE_COMMENT, PULL_REQUEST_REVIEW]) {
"""
    + _DISCUSSION
    + """
      }
    }
  }
}
"""
)


def _now():
    return datetime.now(UTC)


def _timestamp(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _notify_desktop(message, inbox=None):
    try:
        if sys.platform == "win32":
            program = (
                "import ctypes, os, sys, threading\n"
                "threading.Timer(20, os._exit, args=(0,)).start()\n"
                "report = sys.argv[2] if len(sys.argv) == 3 else None\n"
                "result = ctypes.windll.user32.MessageBoxW(None, sys.argv[1], 'OSS Sweep', 0x40144 if report else 0x40040)\n"
                "if result == 6 and report: os.startfile(report)\n"
                "os._exit(0)\n"
            )
            subprocess.Popen(
                [sys.executable, "-I", "-c", program, message]
                + ([str(inbox)] if inbox else []),
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        if sys.platform.startswith("linux"):
            result = subprocess.run(
                ["notify-send", "--", "OSS Sweep", message],
                timeout=5,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    return False


@dataclass
class _Cycle:
    cursor: str | None
    cursors: set[str]
    pending: dict[str, list[int]] | None
    checked: int


@dataclass(frozen=True)
class _Change:
    """A local alert operation. A missing message resolves the condition."""

    key: str
    message: str | None = None
    url: str | None = None
    fingerprint: str = ""
    once: bool = False
    keep_head: str | None = None
    observed_draft: bool = False
    preserve_draft: bool = False

    def apply(self, connection: sqlite3.Connection) -> dict | None:
        if self.message is None:
            connection.execute(
                """
                UPDATE alert SET resolved_at = ?
                WHERE key = ? AND resolved_at IS NULL AND fingerprint IS NOT ?
                    AND (observed_draft = 0 OR ?)
                """,
                (_timestamp(_now()), self.key, self.keep_head, not self.preserve_draft),
            )
            if self.keep_head is not None:
                connection.execute(
                    "UPDATE alert SET observed_draft = ? "
                    "WHERE key = ? AND resolved_at IS NULL AND fingerprint = ? "
                    "AND observed_draft != ?",
                    (self.observed_draft, self.key, self.keep_head, self.observed_draft),
                )
            return None

        active = connection.execute(
            "SELECT id, fingerprint, observed_draft FROM alert "
            "WHERE key = ? AND resolved_at IS NULL",
            (self.key,),
        ).fetchone()
        if active is not None and active["fingerprint"] == self.fingerprint:
            if active["observed_draft"] != self.observed_draft:
                connection.execute(
                    "UPDATE alert SET observed_draft = ? WHERE id = ?",
                    (self.observed_draft, active["id"]),
                )
            return None
        moment = _timestamp(_now())
        if active is not None:
            connection.execute(
                "UPDATE alert SET resolved_at = ? WHERE key = ? AND resolved_at IS NULL",
                (moment, self.key),
            )
        if (
            self.once
            and connection.execute(
                "SELECT 1 FROM alert WHERE key = ? AND fingerprint = ?",
                (self.key, self.fingerprint),
            ).fetchone()
            is not None
        ):
            return None
        cursor = connection.execute(
            """
            INSERT INTO alert(key, fingerprint, message, url, created_at, observed_draft)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (self.key, self.fingerprint, self.message, self.url, moment, self.observed_draft),
        )
        return {
            "id": cursor.lastrowid,
            "key": self.key,
            "message": self.message,
            "url": self.url,
            "created_at": moment,
            "resolved_at": None,
        }


class AlertStore:
    """Store active conditions and their history in the worker state directory."""

    def __init__(self, state_dir: Path, *, desktop: bool = False):
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "alerts.sqlite3"
        self.desktop = desktop
        with closing(self._connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS alert (
                    id INTEGER PRIMARY KEY,
                    key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    message TEXT NOT NULL,
                    url TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    observed_draft INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_alert_key ON alert(key)
                    WHERE resolved_at IS NULL;
                CREATE INDEX IF NOT EXISTS alert_fingerprint ON alert(key, fingerprint);
                CREATE TABLE IF NOT EXISTS monitor_progress (
                    account TEXT PRIMARY KEY,
                    cursor TEXT NOT NULL,
                    cursors TEXT NOT NULL,
                    pending TEXT NOT NULL,
                    checked INTEGER NOT NULL,
                    include_drafts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS monitor_health (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    failures INTEGER NOT NULL
                );
            """)
            self._ensure_monitor_columns(connection)

    @staticmethod
    def _ensure_monitor_columns(connection):
        columns = (("alert", "observed_draft"), ("monitor_progress", "include_drafts"))

        def has_column(table, column):
            return any(
                row["name"] == column
                for row in connection.execute(f"PRAGMA table_info({table})")
            )

        if all(has_column(table, column) for table, column in columns):
            return
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for table, column in columns:
                if not has_column(table, column):
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def record(self, key: str, message: str, *, url: str | None = None) -> dict | None:
        """Record one active condition and deliver its popup after commit."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            alert = _Change(key, message, url).apply(connection)
        if alert is not None and self.desktop:
            alert["desktop_delivered"] = _notify_desktop(message)
        return alert

    def resolve(self, key: str):
        with closing(self._connect()) as connection, connection:
            _Change(key).apply(connection)

    def list(self, active_only: bool = False) -> list[dict]:
        query = "SELECT id, key, message, url, created_at, resolved_at FROM alert"
        if active_only:
            query += " WHERE resolved_at IS NULL"
        with closing(self._connect()) as connection:
            return [
                dict(row) for row in connection.execute(query + " ORDER BY id DESC")
            ]

    def _cycle(self, prefix, include_drafts):
        with closing(self._connect()) as connection:
            saved = connection.execute(
                "SELECT cursor, cursors, pending, checked, include_drafts "
                "FROM monitor_progress WHERE account = ?",
                (prefix,),
            ).fetchone()
            if saved is not None and saved["include_drafts"] == include_drafts:
                return _Cycle(
                    saved["cursor"],
                    set(json.loads(saved["cursors"])),
                    json.loads(saved["pending"]),
                    saved["checked"],
                )
            active = connection.execute(
                "SELECT id, key FROM alert WHERE resolved_at IS NULL AND substr(key, 1, ?) = ?",
                (len(prefix), prefix),
            )
            pending = {}
            for row in active:
                key = row["key"].rsplit(":", 1)[0]
                pending.setdefault(key, []).append(row["id"])
            return _Cycle(None, set(), pending, 0)

    def _save_page(self, prefix, cycle, changes, *, include_drafts):
        alerts = []
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            for change in changes:
                alert = change.apply(connection)
                if alert is not None:
                    alerts.append(alert)
            if cycle.cursor is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO monitor_progress"
                    "(account, cursor, cursors, pending, checked, include_drafts)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        prefix,
                        cycle.cursor,
                        json.dumps(sorted(cycle.cursors)),
                        json.dumps(cycle.pending),
                        cycle.checked,
                        include_drafts,
                    ),
                )
                return alerts

            if cycle.pending:
                moment = _timestamp(_now())
                connection.executemany(
                    "UPDATE alert SET resolved_at = ? WHERE id = ? AND resolved_at IS NULL",
                    (
                        (moment, identity)
                        for identities in cycle.pending.values()
                        for identity in identities
                    ),
                )
            connection.execute(
                "DELETE FROM monitor_progress WHERE account = ?", (prefix,)
            )
        return alerts

    def _monitor_health(self, failed):
        key = "monitor:github.com:unavailable"
        with closing(self._connect()) as connection, connection:
            if failed:
                connection.execute(
                    "INSERT INTO monitor_health(id, failures) VALUES (1, 1)"
                    " ON CONFLICT(id) DO UPDATE SET failures = min(failures + 1, 2)"
                )
                failures = connection.execute(
                    "SELECT failures FROM monitor_health WHERE id = 1"
                ).fetchone()[0]
            else:
                connection.execute("DELETE FROM monitor_health WHERE id = 1")
                failures = 0
        if failures == 0:
            self.resolve(key)
        elif failures == 2:
            return self.record(
                key,
                "The pull request monitor could not make progress in two consecutive runs. "
                "Check gh auth status --hostname github.com and the monitor log.",
            )
        return None


class _GatewayTimeout(GitHubError):
    pass


class _InvalidCursor(GitHubError):
    pass


def _partial_inventory_data(payload):
    data = payload.get("data")
    viewer = data.get("viewer") if isinstance(data, dict) else None
    pulls = viewer.get("pullRequests") if isinstance(viewer, dict) else None
    nodes = pulls.get("nodes") if isinstance(pulls, dict) else None
    errors = payload.get("errors")
    if not isinstance(nodes, list) or not isinstance(errors, list):
        return None

    missing = {index for index, node in enumerate(nodes) if node is None}
    if not missing or len(missing) == len(nodes):
        return None

    reported = set()
    for error in errors:
        path = error.get("path") if isinstance(error, dict) else None
        if (
            not isinstance(path, list)
            or len(path) != 4
            or path[:3] != ["viewer", "pullRequests", "nodes"]
            or type(path[3]) is not int
            or path[3] not in missing
            or error.get("type") != "INTERNAL"
        ):
            return None
        reported.add(path[3])
    return data if reported == missing else None


class GitHubPullRequests:
    """Read bounded GraphQL queries with the active github.com CLI credential."""

    def __init__(self, *, max_seconds=120):
        self.deadline = time.monotonic() + max_seconds
        self.page_size = _PR_PAGE_SIZE

    def _query(self, query, **variables):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitHubError("The GitHub monitor exceeded its time limit.")
        command = [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "graphql",
            "--raw-field",
            "query=" + query,
        ]
        for name, value in variables.items():
            if value is None:
                continue
            flag = "--field" if type(value) is int else "--raw-field"
            command.extend((flag, f"{name}={value}"))
        try:
            result = subprocess.run(
                command,
                check=False,
                timeout=min(25, remaining),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW
                if sys.platform == "win32"
                else 0,
                env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat"},
            )
        except FileNotFoundError:
            raise GitHubError(
                "Install GitHub CLI and sign in to github.com with gh auth login."
            ) from None
        except subprocess.TimeoutExpired:
            raise GitHubError("A GitHub monitor request timed out.") from None
        except OSError:
            raise GitHubError("GitHub CLI could not start.") from None
        if len(result.stdout) > 4 * 1024 * 1024:
            raise GitHubError("GitHub returned an oversized monitor response.")
        try:
            payload = json.loads(result.stdout)
        except (ValueError, UnicodeError, RecursionError):
            payload = None
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and any(
                isinstance(error, dict)
                and error.get("type") == "INVALID_CURSOR_ARGUMENTS"
                for error in errors
            ):
                raise _InvalidCursor("GitHub rejected the pagination cursor.")
        if result.returncode and re.search(
            rb"\bHTTP (502|504)\b", result.stderr or b""
        ):
            raise _GatewayTimeout(
                "GitHub could not complete this page. Continue from the saved cursor."
            )
        if (
            query == _INVENTORY
            and isinstance(payload, dict)
            and not re.search(rb"\bHTTP [45]\d\d\b", result.stderr or b"")
        ):
            partial = _partial_inventory_data(payload)
            if partial is not None:
                return partial
        if result.returncode:
            raise GitHubError(
                "GitHub CLI could not read pull requests. Check gh auth status and GitHub availability."
            )
        if (
            not isinstance(payload, dict)
            or payload.get("errors")
            or not isinstance(payload.get("data"), dict)
        ):
            raise GitHubError(
                "GitHub could not complete the monitor query. Check account access and try again."
            )
        return payload["data"]

    def inventory(self, after, since):
        # Large rollups can exceed GitHub's query deadline. Split timed-out
        # pages at the same cursor. Never retry authorization or quota failures.
        while True:
            try:
                return self._query(
                    _INVENTORY,
                    after=after,
                    size=self.page_size,
                    discussionSize=5,
                    since=since,
                ).get("viewer")
            except _GatewayTimeout:
                if self.page_size <= 12:
                    raise
                self.page_size //= 2

    def account(self):
        viewer = self._query("query { viewer { login } }").get("viewer")
        return viewer.get("login") if isinstance(viewer, dict) else None

    def discussion(self, node_id, before, since):
        node = self._query(
            _MORE_DISCUSSION,
            id=node_id,
            before=before,
            size=_DISCUSSION_PAGE_SIZE,
            since=since,
        ).get("node")
        if not isinstance(node, dict):
            raise GitHubError("GitHub did not return the pull request discussion.")
        return node.get("timelineItems")


def _connection(value, size, more_field, cursor_field):
    if isinstance(value, dict):
        nodes, page = value.get("nodes"), value.get("pageInfo")
        if isinstance(nodes, list) and len(nodes) <= size and isinstance(page, dict):
            more, cursor = page.get(more_field), page.get(cursor_field)
            if more is False:
                return nodes, None
            if (
                more is True
                and nodes
                and isinstance(cursor, str)
                and 0 < len(cursor) <= 1024
            ):
                return nodes, cursor
    raise GitHubError("GitHub returned a malformed monitor page.")


def _pull_request(pr):
    if pr is None:
        raise GitHubError("GitHub could not read a pull request on this inventory page.")
    if isinstance(pr, dict) and type(pr.get("number")) is int and pr["number"] > 0:
        repository = pr.get("repository")
        repo = repository.get("nameWithOwner") if isinstance(repository, dict) else None
        try:
            return validate_repo(repo), pr["number"]
        except ValueError:
            pass
    raise GitHubError("GitHub returned an invalid pull request identity.")


def _valid_id(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and all(33 <= ord(char) <= 126 for char in value)
    )


def _latest_discussion(client, pr, since, discussion_budget):
    cutoff = datetime.fromisoformat(since)
    page = pr.get("timelineItems")
    cursors = set()
    while True:
        nodes, before = _connection(
            page, _DISCUSSION_PAGE_SIZE, "hasPreviousPage", "startCursor"
        )
        for item in reversed(nodes):
            if not isinstance(item, dict):
                raise GitHubError(
                    "GitHub returned a malformed pull request discussion event."
                )
            if item.get("isMinimized") is True:
                continue
            if item.get("__typename") == "IssueComment":
                stamp = item.get("createdAt")
            elif item.get("__typename") == "PullRequestReview":
                if item.get("state") != "COMMENTED":
                    continue
                stamp = item.get("submittedAt")
            else:
                raise GitHubError(
                    "GitHub returned an unknown pull request discussion event."
                )
            try:
                recent = datetime.fromisoformat(stamp) >= cutoff
            except (ValueError, TypeError):
                raise GitHubError(
                    "GitHub returned an invalid pull request discussion timestamp."
                ) from None
            if not recent:
                continue
            if item.get("viewerDidAuthor") is True:
                return None
            author = item.get("author")
            association = item.get("authorAssociation")
            if (
                isinstance(author, dict)
                and author.get("__typename") == "User"
                and association in _MAINTAINERS
            ):
                if not _valid_id(item.get("id")):
                    raise GitHubError(
                        "GitHub returned an invalid pull request discussion event ID."
                    )
                return item["id"]
        if before is None:
            return None
        if before in cursors or not _valid_id(pr.get("id")):
            raise GitHubError(
                "GitHub returned an invalid discussion pagination cursor."
            )
        if not discussion_budget[0]:
            raise GitHubError("The monitor reached its discussion page limit.")
        discussion_budget[0] -= 1
        cursors.add(before)
        page = client.discussion(pr["id"], before, since)


def _ci_status(pr):
    head, commits = pr.get("headRefOid"), pr.get("commits")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise GitHubError("GitHub returned an invalid pull request head.")
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    latest = nodes[0] if isinstance(nodes, list) and len(nodes) == 1 else None
    commit = latest.get("commit") if isinstance(latest, dict) else None
    if (
        not isinstance(commit, dict)
        or commit.get("oid") != head
        or "statusCheckRollup" not in commit
    ):
        raise GitHubError(
            "GitHub did not return check status for the current pull request head."
        )
    rollup = commit["statusCheckRollup"]
    if rollup is None:
        return head, "NONE"
    state = rollup.get("state") if isinstance(rollup, dict) else None
    if state not in ("ERROR", "EXPECTED", "FAILURE", "PENDING", "SUCCESS"):
        raise GitHubError("GitHub returned an unknown check status.")
    return head, state


def _plan_pr(client, pr, key, label, url, since, discussion_budget, *, include_drafts):
    changes, errors = [], []
    draft = pr.get("isDraft")

    def update(kind, message, *, target=url, fingerprint="", once=False):
        alert_key = f"{key}:{kind}"
        if message is None:
            changes.append(_Change(alert_key))
        else:
            changes.append(
                _Change(
                    alert_key, f"{label}. {message}", target, fingerprint, once,
                    observed_draft=draft,
                )
            )

    if draft is True and not include_drafts:
        for kind in ("changes", "conflict", "ci", "discussion"):
            changes.append(_Change(f"{key}:{kind}", preserve_draft=True))
        return changes, errors
    if type(draft) is not bool:
        return changes, [f"{label}. GitHub did not return the draft state."]

    decision, mergeable = pr.get("reviewDecision"), pr.get("mergeable")
    if decision == "CHANGES_REQUESTED":
        update("changes", "A reviewer requested changes.", target=url + "/files")
    elif "reviewDecision" in pr and decision in (None, "APPROVED", "REVIEW_REQUIRED"):
        update("changes", None)
    else:
        errors.append(f"{label}. GitHub returned an unknown review decision.")
    if mergeable == "CONFLICTING":
        update("conflict", "The branch has merge conflicts.")
    elif mergeable == "MERGEABLE":
        update("conflict", None)
    elif mergeable != "UNKNOWN":
        errors.append(f"{label}. GitHub returned an unknown merge state.")

    try:
        head, ci = _ci_status(pr)
    except GitHubError as error:
        errors.append(f"{label}. {error}")
    else:
        if ci in ("ERROR", "FAILURE"):
            update(
                "ci",
                "Checks failed on the current commit.",
                target=url + "/checks",
                fingerprint=head,
            )
        elif ci in ("SUCCESS", "NONE"):
            update("ci", None)
        else:
            # A rerun can pass through pending without changing the underlying failure.
            changes.append(_Change(f"{key}:ci", keep_head=head, observed_draft=draft))

    try:
        latest = _latest_discussion(client, pr, since, discussion_budget)
    except GitHubError as error:
        errors.append(f"{label}. {error}")
    else:
        message = "Review a recent maintainer comment." if latest else None
        update("discussion", message, fingerprint=latest or "", once=True)
    return changes, errors


def _result():
    return {
        "status": "ok",
        "complete": False,
        "checked": 0,
        "cycle_checked": 0,
        "alerts": [],
        "errors": [],
    }


def _monitor(store, client, max_pages, *, include_drafts):
    result = _result()
    try:
        login = client.account()
        if not isinstance(login, str) or not _LOGIN.fullmatch(login):
            raise GitHubError("GitHub did not return a valid account identity.")
    except GitHubError as error:
        result["errors"].append(str(error))
        return result, True
    prefix = f"github:{login.lower()}:"
    cycle = store._cycle(prefix, include_drafts)
    since = _timestamp(_now() - _DISCUSSION_AGE)
    checked = set()
    read_failed = False
    discussion_budget = [_MAX_DISCUSSION_REQUESTS]
    for _ in range(max_pages):
        try:
            viewer = client.inventory(cycle.cursor, since)
            page_login = viewer.get("login") if isinstance(viewer, dict) else None
            if not isinstance(page_login, str) or page_login.lower() != login.lower():
                raise GitHubError(
                    "The authenticated GitHub account changed during the monitor run."
                )
            nodes, after = _connection(
                viewer.get("pullRequests"), _PR_PAGE_SIZE, "hasNextPage", "endCursor"
            )
            if after in cycle.cursors:
                raise _InvalidCursor(
                    "GitHub repeated a pull request pagination cursor."
                )
        except _InvalidCursor as error:
            cycle.pending = None
            cycle.cursor = None
            store._save_page(prefix, cycle, [], include_drafts=include_drafts)
            result["errors"].append(
                f"{error} The next run starts a new inventory cycle."
            )
            break
        except GitHubError as error:
            result["errors"].append(str(error))
            read_failed = True
            break
        # Finish all discussion requests before taking the worker database write lock.
        changes = []
        for pr in nodes:
            try:
                repo, number = _pull_request(pr)
            except GitHubError as error:
                result["errors"].append(str(error))
                cycle.pending = None
                continue
            key = f"{prefix}{repo.lower()}#{number}"
            if cycle.pending is not None:
                cycle.pending.pop(key, None)
            if key in checked:
                continue
            checked.add(key)
            cycle.checked += 1
            url = f"https://github.com/{repo}/pull/{number}"
            planned, errors = _plan_pr(
                client,
                pr,
                key,
                f"{repo}#{number}",
                url,
                since,
                discussion_budget,
                include_drafts=include_drafts,
            )
            changes.extend(planned)
            result["errors"].extend(errors)
        cycle.cursor = after
        if after is not None:
            cycle.cursors.add(after)
        result["alerts"].extend(
            store._save_page(prefix, cycle, changes, include_drafts=include_drafts)
        )
        if after is None:
            result["complete"] = cycle.pending is not None
            if not result["complete"] and not result["errors"]:
                result["errors"].append(
                    "An earlier inventory page was incomplete. "
                    "The next run starts a new inventory cycle."
                )
            break
    result["checked"] = len(checked)
    result["cycle_checked"] = cycle.checked
    return result, read_failed and not checked


def monitor_pull_requests(
    state_dir: Path, *, desktop=False, max_pages=10, client=None, inbox=None,
    include_drafts=False,
) -> dict:
    """Check the current github.com account for open pull requests requiring action."""
    if type(max_pages) is not int or not 1 <= max_pages <= 200:
        raise ValueError("Monitor page limit must be an integer from 1 to 200.")
    if inbox is not None:
        inbox = Path(inbox).resolve()
        if inbox.suffix.lower() != ".html":
            raise ValueError("Use an .html path for the inbox")
    store = AlertStore(state_dir)
    # A separate lock does not hold up worker alerts during network requests.
    with closing(
        sqlite3.connect(store.state_dir / "alert-monitor.sqlite3", timeout=0)
    ) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode not in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise
            result = _result()
            result["status"] = "partial"
            result["errors"].append("A monitor run is already active.")
            return result
        if client is None:
            client = GitHubPullRequests(max_seconds=min(1200, max(120, 12 * max_pages)))
        result, unavailable = _monitor(
            store, client, max_pages, include_drafts=include_drafts
        )
        alerts = result["alerts"]
        health_alert = store._monitor_health(unavailable)
        if health_alert is not None:
            alerts.append(health_alert)
        if inbox:
            from .inbox import write_inbox

            write_inbox(state_dir, inbox, result)
            result["inbox"] = str(inbox)
        if desktop and alerts:
            alerts.sort(key=lambda a: a["key"].endswith((":ci", ":conflict")))
            message = "\n".join(alert["message"] for alert in alerts[:5])
            if len(alerts) > 5:
                message += f"\n{len(alerts) - 5} more alerts."
            if inbox and sys.platform == "win32":
                message += "\n\nOpen the local PR inbox?"
            elif inbox:
                message += f"\n\nSee {inbox} for links."
            else:
                message += "\n\nRun oss-sweep alerts for links."
            if not _notify_desktop(message, inbox):
                result["errors"].append(
                    "Desktop delivery failed. The alerts are in the local inbox."
                )
    if result["errors"]:
        result["status"] = "partial"
    return result
