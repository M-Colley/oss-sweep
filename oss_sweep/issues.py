"""Issue-linked task preparation and resumable local issue inventories."""

from collections import OrderedDict, defaultdict
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from .github import validate_repo
from .tasks import attach_issue, prepare_task, safe_source_path


class IssueCatalog:
    """Keep scan checkpoints and logical issue work separate from task revisions."""

    def __init__(self, path, *, read_only=False):
        self.path = Path(path).resolve()
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS issues (
                    repository TEXT NOT NULL, number INTEGER NOT NULL, state TEXT NOT NULL,
                    record_json TEXT NOT NULL, PRIMARY KEY(repository, number));
                CREATE TABLE IF NOT EXISTS scans (
                    scope TEXT PRIMARY KEY, checkpoint_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS prepared (
                    repository TEXT NOT NULL, number INTEGER NOT NULL, task_id TEXT NOT NULL,
                    enqueued INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(repository, number));
                CREATE TABLE IF NOT EXISTS prepared_branches (
                    task_id TEXT PRIMARY KEY, base_branch TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS failures (
                    repository TEXT NOT NULL, number INTEGER NOT NULL, error TEXT NOT NULL,
                    PRIMARY KEY(repository, number));
                CREATE TABLE IF NOT EXISTS branch_failures (
                    repository TEXT NOT NULL, number INTEGER NOT NULL, base_branch TEXT NOT NULL,
                    error TEXT NOT NULL, PRIMARY KEY(repository, number, base_branch));
            """)

    @contextmanager
    def _transaction(self):
        target = self.path.as_uri() + "?mode=ro" if self.read_only else str(self.path)
        with closing(sqlite3.connect(target, timeout=10, uri=self.read_only)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection

    @staticmethod
    def scope(repository, state, labels, *, newest_first=False):
        filters = [repository.lower(), state, sorted(label.casefold() for label in labels)]
        if newest_first:
            filters.append("newest-first")
        return hashlib.sha256(json.dumps(filters, separators=(",", ":")).encode()).hexdigest()

    def checkpoint(self, scope):
        with self._transaction() as connection:
            row = connection.execute("SELECT checkpoint_json FROM scans WHERE scope=?", (scope,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_page(self, repository, records, scope=None, checkpoint=None):
        validate_repo(repository)
        with self._transaction() as connection:
            for record in records:
                encoded = json.dumps(record, ensure_ascii=True, sort_keys=True)
                if len(encoded) > 65536:
                    raise ValueError("Issue record exceeds its local catalog bound")
                connection.execute("INSERT INTO issues VALUES(?,?,?,?) ON CONFLICT(repository,number) "
                                   "DO UPDATE SET state=excluded.state,record_json=excluded.record_json",
                                   (repository, record["number"], record["state"], encoded))
            if scope is not None and checkpoint is not None:
                connection.execute("INSERT INTO scans VALUES(?,?) ON CONFLICT(scope) "
                                   "DO UPDATE SET checkpoint_json=excluded.checkpoint_json",
                                   (scope, json.dumps(checkpoint, sort_keys=True)))

    def records(self, repository, state, labels, numbers=(), *, newest_first=False):
        direction = "DESC" if newest_first else "ASC"
        with self._transaction() as connection:
            rows = connection.execute(
                f"SELECT record_json FROM issues WHERE repository=? ORDER BY number {direction}", (repository,)
            )
            for row in rows:
                record = json.loads(row[0])
                if (state != "all" and record["state"] != state
                        or numbers and record["number"] not in numbers
                        or not {label.casefold() for label in labels}.issubset({label.casefold() for label in record["labels"]})):
                    continue
                yield record

    def prepared(self, repository, number):
        with self._transaction() as connection:
            if self._has_branch_table(connection, "prepared_branches"):
                row = connection.execute("SELECT task_id,enqueued,base_branch FROM prepared "
                                         "LEFT JOIN prepared_branches USING(task_id) WHERE repository=? AND number=?",
                                         (repository, number)).fetchone()
            else:
                row = connection.execute("SELECT task_id,enqueued,NULL AS base_branch FROM prepared "
                                         "WHERE repository=? AND number=?", (repository, number)).fetchone()
        if row is None:
            return None
        if not re.fullmatch(r"[a-f0-9]{24}", row["task_id"]):
            raise ValueError("Invalid issue task mapping in the local catalog")
        mapping = {"task_id": row["task_id"], "enqueued": bool(row["enqueued"])}
        if row["base_branch"] is not None:
            mapping["base_branch"] = row["base_branch"]
        return mapping

    def register(self, repository, number, task_id, refresh=False, *, base_branch=None):
        with self._transaction() as connection:
            if base_branch is not None:
                connection.execute("INSERT OR IGNORE INTO prepared_branches VALUES(?,?)", (task_id, base_branch))
            if refresh:
                connection.execute("INSERT INTO prepared VALUES(?,?,?,0) ON CONFLICT(repository,number) DO UPDATE SET "
                                   "enqueued=CASE WHEN prepared.task_id=excluded.task_id THEN prepared.enqueued ELSE 0 END,"
                                   "task_id=excluded.task_id", (repository, number, task_id))
            else:
                connection.execute("INSERT OR IGNORE INTO prepared VALUES(?,?,?,0)", (repository, number, task_id))
            if base_branch is None:
                connection.execute("DELETE FROM failures WHERE repository=? AND number=?", (repository, number))
            else:
                connection.execute("DELETE FROM branch_failures WHERE repository=? AND number=? AND base_branch=?",
                                   (repository, number, base_branch))
        return self.prepared(repository, number)

    def _has_branch_table(self, connection, name):
        if not self.read_only:
            return True
        # Inspect the legacy schema and read the mapping from the same snapshot.
        connection.execute("BEGIN")
        return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                  (name,)).fetchone() is not None

    def failure(self, repository, number, *, base_branch=None):
        with self._transaction() as connection:
            if base_branch is None:
                row = connection.execute("SELECT error FROM failures WHERE repository=? AND number=?",
                                         (repository, number)).fetchone()
            elif self._has_branch_table(connection, "branch_failures"):
                row = connection.execute("SELECT error FROM branch_failures WHERE repository=? AND number=? AND base_branch=?",
                                         (repository, number, base_branch)).fetchone()
            else:
                return None
        return row[0] if row else None

    def record_failure(self, repository, number, error, *, base_branch=None):
        message = str(error)[:4000]
        with self._transaction() as connection:
            if base_branch is None:
                connection.execute("INSERT INTO failures VALUES(?,?,?) ON CONFLICT(repository,number) DO UPDATE SET error=excluded.error",
                                   (repository, number, message))
            else:
                connection.execute("INSERT INTO branch_failures VALUES(?,?,?,?) "
                                   "ON CONFLICT(repository,number,base_branch) DO UPDATE SET error=excluded.error",
                                   (repository, number, base_branch, message))

    def mark_enqueued(self, repository, number, task_id):
        with self._transaction() as connection:
            connection.execute("UPDATE prepared SET enqueued=1 WHERE repository=? AND number=? AND task_id=?",
                               (repository, number, task_id))


class IssueSource:
    """Reuse one repository revision and a bounded blob cache for a campaign."""

    def __init__(self, client, repository, *, base_branch=None):
        self.client, self.repository = client, repository
        self.base_branch = base_branch
        self._snapshot = None
        self._blobs = OrderedDict()
        self._cache_bytes = 0
        self._paths = None
        self._basenames = defaultdict(list)

    def snapshot(self, repository, *, base_branch=None):
        if repository != self.repository:
            raise ValueError("Issue source belongs to a different repository")
        if base_branch is not None and base_branch != self.base_branch:
            raise ValueError("Issue source belongs to a different base branch")
        if self._snapshot is None:
            options = {"base_branch": self.base_branch} if self.base_branch is not None else {}
            self._snapshot = self.client.snapshot(repository, **options)
        return self._snapshot

    def blob(self, repository, sha, max_bytes):
        if repository != self.repository:
            raise ValueError("Issue source belongs to a different repository")
        key = (sha, max_bytes)
        if key in self._blobs:
            self._blobs.move_to_end(key)
            return self._blobs[key]
        content = self.client.blob(repository, sha, max_bytes)
        size = len(content.encode("utf-8"))
        while self._blobs and (self._cache_bytes + size > 16 * 1024 * 1024 or len(self._blobs) >= 256):
            _, removed = self._blobs.popitem(last=False)
            self._cache_bytes -= len(removed.encode("utf-8"))
        if size <= 16 * 1024 * 1024:
            self._blobs[key] = content
            self._cache_bytes += size
        return content

    def mentioned_files(self, issue, comments, maximum):
        if self._paths is None:
            _, _, tree = self.snapshot(self.repository)
            self._paths = {entry["path"] for entry in tree["tree"]
                           if entry.get("type") == "blob" and entry.get("mode") in ("100644", "100755")
                           and safe_source_path(entry.get("path"))}
            for path in sorted(self._paths):
                self._basenames[path.rsplit("/", 1)[-1]].append(path)
        text = "\n".join([issue["title"], issue["body"], *(comment["body"] for comment in comments)])
        candidates = re.findall(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]+", text.replace("\\", "/"))
        selected = []
        for candidate in candidates:
            candidate = candidate.removeprefix("./")
            matches = [candidate] if candidate in self._paths else self._basenames.get(candidate, [])
            if len(matches) == 1 and matches[0] not in selected:
                selected.append(matches[0])
                if len(selected) >= maximum:
                    break
        return selected


def prepare_issue_task(source, issue, limits, *, requested_files=(), comments_limit=3):
    """Preserve issue/comment coverage rather than claiming a verified fix."""
    fields = ("number", "url", "title", "body", "state", "labels", "updated_at", "body_truncated", "comments_total")
    context = {key: issue[key] for key in fields}
    discussion = {"comments": [], "complete": issue["comments_total"] == 0}
    if comments_limit and issue["comments_total"]:
        discussion = source.client.issue_comments(source.repository, issue["number"], limit=comments_limit)
    context["comments"] = discussion["comments"]
    latest_total = discussion.get("comments_total", issue["comments_total"])
    context["comments_total"] = max(latest_total, len(discussion["comments"]))
    context["comments_complete"] = (discussion["complete"] and len(discussion["comments"]) == latest_total
                                    and not any(comment["body_truncated"] for comment in discussion["comments"]))
    requested = list(requested_files) or source.mentioned_files(issue, context["comments"], max(1, limits["max_files"] // 2))
    objective = (f"Investigate GitHub issue {issue['url']} against the pinned source and propose one focused maintenance fix. "
                 "First assess whether it is actionable, already addressed, dependent on upstream work, a feature request, "
                 "or in need of more information/domain expertise. Do not assume an issue is a confirmed bug. "
                 "If a justified fix cannot be established, return an empty diff and explain the evidence gap. "
                 "Check existing related work before any maintainer handoff; an issue snapshot is not a duplicate-PR check.")
    task = prepare_task(source, source.repository, "bugfix", objective, "", requested, limits,
                        base_branch=source.base_branch)
    return attach_issue(task, context)


def check_issue_scope(task, repository, number, *, base_branch=None):
    if task["repository"].casefold() != repository.casefold() or task.get("issue", {}).get("number") != number:
        raise ValueError("Saved task belongs to another repository or issue. Use --refresh with the selected --issue to rebuild it.")
    if task.get("base_branch") != base_branch:
        raise ValueError("Saved task targets a different base branch. Use --refresh to prepare it again.")
