"""Persistent local queue with immutable snapshots and explicit recovery.

Claiming does not spend a model budget. Reserve separately before inference.
Running jobs never expire or replay: recovery requires review because provider
spend might be unresolved. Requeue only confirmed pre-inference interruptions.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3

from .tasks import validate_task

_APP_ID = 0x4F535751
_STATUSES = ("queued", "running", "completed", "failed", "blocked", "interrupted", "needs_review", "cancelled")
_FINISH_STATUSES = ("completed", "failed", "blocked", "interrupted", "needs_review")
_COLUMNS = ("id", "task_json", "repository", "kind", "objective", "status", "created_at",
            "updated_at", "worker_id", "error", "result_json")
_SUMMARY_COLUMNS = ", ".join(column for column in _COLUMNS if column != "task_json")
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_TASK_BYTES = 8 * 1024 * 1024


def _timestamp():
    return datetime.now(timezone.utc).isoformat()


def _identifier(value, name):
    if (not isinstance(value, str) or not 1 <= len(value) <= 80 or not value.strip()
            or any(not 32 <= ord(character) <= 126 for character in value)):
        raise ValueError(f"{name} must be 1–80 printable ASCII characters")
    return value


def _task_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{24}", value):
        raise ValueError("Task ID must be its complete 24-character lowercase hexadecimal ID")
    return value


def _safe_text(value, name, maximum):
    if not isinstance(value, str) or any(ord(char) < 32 and char not in "\n\r\t" or ord(char) == 127 for char in value):
        raise ValueError(f"{name} must be safe text")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise ValueError(f"{name} must be valid UTF-8 text") from None
    if size > maximum:
        raise ValueError(f"{name} exceeds its {maximum}-byte limit")
    return value


def _canonical(value, maximum, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    try:
        encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(f"{name} must contain bounded JSON data") from None
    if len(encoded) > maximum:
        raise ValueError(f"{name} exceeds its {maximum}-byte JSON limit")
    return encoded


class TaskQueue:
    def __init__(self, db_path):
        if not isinstance(db_path, (str, Path)) or str(db_path) in ("", ":memory:"):
            raise ValueError("db_path must name a persistent queue SQLite file")
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as conn:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
            if not tables and app_id == 0 and version == 0:
                statuses = ",".join("'" + status + "'" for status in _STATUSES)
                conn.execute(f"""CREATE TABLE jobs (
                    id TEXT PRIMARY KEY NOT NULL,
                    task_json TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ({statuses})),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    worker_id TEXT,
                    error TEXT,
                    result_json TEXT,
                    CHECK(status != 'running' OR worker_id IS NOT NULL)
                )""")
                conn.execute("CREATE INDEX jobs_status ON jobs(status)")
                conn.execute(f"PRAGMA application_id = {_APP_ID}")
                conn.execute("PRAGMA user_version = 1")
            elif app_id != _APP_ID or version != 1 or tables != {"jobs"}:
                raise ValueError("Unsupported or unrelated queue database schema")
            if tuple(row[1] for row in conn.execute("PRAGMA table_info(jobs)")) != _COLUMNS:
                raise ValueError("Unsupported queue database columns")

    @contextmanager
    def _transaction(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _get(conn, task_id):
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (_task_key(task_id),)).fetchone()
        if row is None:
            raise ValueError("Unknown queued task")
        return row

    @staticmethod
    def _summary(row):
        result = json.loads(row["result_json"]) if row["result_json"] is not None else None
        report = result.get("report") if result is not None else None
        return {key: row[key] for key in ("id", "repository", "kind", "objective", "status", "created_at",
                                          "updated_at", "worker_id", "error")} | {"result": report, "report": report}

    def enqueue(self, task):
        # Validate an owned JSON snapshot, so caller mutations cannot alter it.
        encoded = _canonical(task, MAX_TASK_BYTES, "Task")
        snapshot = json.loads(encoded)
        validate_task(snapshot)
        with self._transaction() as conn:
            existing = conn.execute("SELECT status FROM jobs WHERE id = ?", (snapshot["id"],)).fetchone()
            if existing is not None:
                return {"id": snapshot["id"], "status": existing["status"], "already_present": True}
            timestamp = _timestamp()
            conn.execute(
                "INSERT INTO jobs (id, task_json, repository, kind, objective, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
                (snapshot["id"], encoded, snapshot["repository"], snapshot["kind"], snapshot["objective"], timestamp, timestamp),
            )
            return {"id": snapshot["id"], "status": "queued", "already_present": False}

    def get(self, task_id):
        with self._transaction() as conn:
            row = self._get(conn, task_id)
            task = json.loads(row["task_json"])
            validate_task(task)
            return {"id": row["id"], "task": task, "status": row["status"], "worker_id": row["worker_id"],
                    "result": json.loads(row["result_json"]) if row["result_json"] is not None else None,
                    "error": row["error"], "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def counts(self):
        counts = dict.fromkeys(_STATUSES, 0)
        with self._transaction() as conn:
            for row in conn.execute("SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"):
                counts[row["status"]] = row["count"]
        return counts

    def list(self, limit=100, status=None):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Queue list limit must be an integer from 1 to 1000")
        if status is not None and status not in _STATUSES:
            raise ValueError("Unknown queue status filter")
        where = " WHERE status = ?" if status is not None else ""
        parameters = (status, limit) if status is not None else (limit,)
        with self._transaction() as conn:
            return [self._summary(row) for row in conn.execute(
                f"SELECT {_SUMMARY_COLUMNS} FROM jobs{where} ORDER BY rowid LIMIT ?", parameters
            )]

    def running_ids(self, worker_id):
        _identifier(worker_id, "Worker ID")
        with self._transaction() as conn:
            return [row["id"] for row in conn.execute(
                "SELECT id FROM jobs WHERE status = 'running' AND worker_id = ?", (worker_id,)
            )]

    def claim(self, worker_id, *, resume_id=None):
        _identifier(worker_id, "Worker ID")
        with self._transaction() as conn:
            if resume_id is None:
                row = conn.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY rowid LIMIT 1").fetchone()
            else:
                # A scheduled retry must still be blocked by this same worker.
                # Never claim a cancelled job or another worker's blocked job.
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND status = 'blocked' AND worker_id = ?",
                    (_task_key(resume_id), worker_id),
                ).fetchone()
            if row is None:
                return None
            task = json.loads(row["task_json"])
            validate_task(task)
            conn.execute("UPDATE jobs SET status = 'running', worker_id = ?, updated_at = ? WHERE id = ?",
                         (worker_id, _timestamp(), row["id"]))
            return {"id": row["id"], "task": task, "status": "running", "worker_id": worker_id}

    def finish(self, task_id, worker_id, status, result=None, error=None):
        _identifier(worker_id, "Worker ID")
        if not isinstance(status, str) or status not in _FINISH_STATUSES:
            raise ValueError("Finish status must be completed, failed, blocked, interrupted or needs_review")
        error = _safe_text(error, "Error", 4096) if error is not None else None
        encoded = _canonical(result, MAX_RESULT_BYTES, "Result") if result is not None else None
        snapshot = json.loads(encoded) if encoded is not None else None
        if snapshot is not None and "report" in snapshot:
            _safe_text(snapshot["report"], "Result report path", 4096)
        with self._transaction() as conn:
            row = self._get(conn, task_id)
            if row["status"] != "running" or row["worker_id"] != worker_id:
                raise ValueError("Only the current running worker may finish this task")
            conn.execute("UPDATE jobs SET status = ?, result_json = ?, error = ?, updated_at = ? WHERE id = ?",
                         (status, encoded, error, _timestamp(), task_id))

    def requeue(self, task_id):
        with self._transaction() as conn:
            row = self._get(conn, task_id)
            if row["status"] not in ("blocked", "interrupted"):
                raise ValueError("Only confirmed pre-inference blocked or interrupted tasks can be requeued")
            conn.execute("UPDATE jobs SET status = 'queued', worker_id = NULL, error = NULL, result_json = NULL, "
                         "updated_at = ? WHERE id = ?", (_timestamp(), task_id))
            return self._summary(self._get(conn, task_id))

    def recover(self, task_id):
        with self._transaction() as conn:
            row = self._get(conn, task_id)
            if row["status"] != "running":
                raise ValueError("Only a running task can be recovered")
            error = ("Recovered a running task after a possible worker crash. Outcome and provider spend are unknown. "
                     "Review provider usage and existing artifacts before any new inference. This task will not be retried automatically.")
            conn.execute("UPDATE jobs SET status = 'needs_review', error = ?, updated_at = ? WHERE id = ?",
                         (error, _timestamp(), task_id))
            return self._summary(self._get(conn, task_id))

    def cancel(self, task_id):
        with self._transaction() as conn:
            row = self._get(conn, task_id)
            if row["status"] not in ("queued", "blocked", "interrupted"):
                raise ValueError("Only queued, blocked or interrupted tasks can be cancelled; running tasks must be reviewed")
            conn.execute("UPDATE jobs SET status = 'cancelled', worker_id = NULL, updated_at = ? WHERE id = ?",
                         (_timestamp(), task_id))
            return self._summary(self._get(conn, task_id))
