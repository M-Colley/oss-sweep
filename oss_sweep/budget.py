"""Transactional local weekly budgets; amounts are integer tokens and micro-USD.

Weeks begin Monday at 00:00 UTC. Pending reservations remain charged to their
origin week and also to every current week until settled. After settlement, the
actual charge belongs only to the origin week. Nothing expires automatically.
This ledger limits scheduling; it cannot enforce a provider subscription quota.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4


class BudgetExceeded(ValueError):
    """A new request would exceed at least one configured weekly cap."""

    def __init__(self, message, *, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


class DuplicateJob(ValueError):
    """This ledger has already reserved this job key, including in a prior week."""


_APP_ID = 0x4F535742
_MAX_INT = 2**63 - 1
_COLUMNS = (
    "id", "job_key", "period_start", "reserved_tokens", "reserved_microusd",
    "actual_tokens", "actual_microusd", "status", "created_at", "settled_at",
)


def _amount(value, name):
    if type(value) is not int or not 0 <= value <= _MAX_INT:
        raise ValueError(f"{name} must be an integer from 0 to {_MAX_INT}")
    return value


def _key(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


class BudgetLedger:
    def __init__(self, db_path, weekly_tokens, weekly_microusd, weekly_jobs, now=None):
        self.caps = {
            "tokens": _amount(weekly_tokens, "weekly_tokens"),
            "microusd": _amount(weekly_microusd, "weekly_microusd"),
            "jobs": _amount(weekly_jobs, "weekly_jobs"),
        }
        if now is not None and not callable(now):
            raise ValueError("now must be callable")
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._timestamp()
        if not isinstance(db_path, (str, Path)) or str(db_path) in ("", ":memory:"):
            raise ValueError("db_path must name a persistent SQLite file")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as conn:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )}
            if not tables and app_id == 0 and version == 0:
                conn.execute("""CREATE TABLE reservations (
                    id TEXT PRIMARY KEY NOT NULL,
                    job_key TEXT UNIQUE NOT NULL,
                    period_start TEXT NOT NULL,
                    reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens >= 0),
                    reserved_microusd INTEGER NOT NULL CHECK(reserved_microusd >= 0),
                    actual_tokens INTEGER CHECK(actual_tokens >= 0),
                    actual_microusd INTEGER CHECK(actual_microusd >= 0),
                    status TEXT NOT NULL CHECK(status IN ('reserved', 'settled')),
                    created_at TEXT NOT NULL,
                    settled_at TEXT,
                    CHECK((status = 'reserved' AND actual_tokens IS NULL AND
                           actual_microusd IS NULL AND settled_at IS NULL) OR
                          (status = 'settled' AND actual_tokens IS NOT NULL AND
                           actual_microusd IS NOT NULL AND settled_at IS NOT NULL))
                )""")
                conn.execute("CREATE INDEX reservations_period ON reservations(period_start, status)")
                conn.execute(f"PRAGMA application_id = {_APP_ID}")
                conn.execute("PRAGMA user_version = 1")
            elif app_id != _APP_ID or version != 1 or tables != {"reservations"}:
                raise ValueError("Unsupported or unrelated budget database schema")
            columns = tuple(r[1] for r in conn.execute("PRAGMA table_info(reservations)"))
            if columns != _COLUMNS:
                raise ValueError("Unsupported budget database columns")
            # Existing v1 ledgers gain the same small, ordered index on first open.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS reservations_pending "
                "ON reservations(created_at, id) WHERE status = 'reserved'"
            )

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

    def _timestamp(self):
        value = self._now()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("now must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _period(timestamp):
        start = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
        start -= timedelta(days=start.weekday())
        return start.isoformat(), (start + timedelta(days=7)).isoformat()

    def _summary(self, conn, timestamp):
        start, end = self._period(timestamp)
        used = dict.fromkeys(self.caps, 0)
        reserved = dict.fromkeys(self.caps, 0)
        outstanding = []
        # Each query uses its own index within the same transaction. Sum in
        # Python because actual charges can overrun SQLite's integer range.
        for tokens, microusd in conn.execute(
            "SELECT actual_tokens, actual_microusd FROM reservations "
            "WHERE period_start = ? AND status = 'settled'",
            (start,),
        ):
            used["tokens"] += tokens
            used["microusd"] += microusd
            used["jobs"] += 1
        for row in conn.execute(
            "SELECT id, job_key, period_start, reserved_tokens, reserved_microusd "
            "FROM reservations WHERE status = 'reserved' ORDER BY created_at, id"
        ):
            reserved["tokens"] += row["reserved_tokens"]
            reserved["microusd"] += row["reserved_microusd"]
            reserved["jobs"] += 1
            outstanding.append(
                {
                    "id": row["id"],
                    "job_key": row["job_key"],
                    "period_start": row["period_start"],
                    "tokens": row["reserved_tokens"],
                    "microusd": row["reserved_microusd"],
                }
            )
        return {
            "period_start": start, "period_end": end, "caps": dict(self.caps),
            "used": used, "reserved": reserved,
            "remaining": {k: max(0, self.caps[k] - used[k] - reserved[k]) for k in self.caps},
            "outstanding_reservations": outstanding,
        }

    def summary(self):
        with self._transaction() as conn:
            return self._summary(conn, self._timestamp())

    def reserve(self, tokens, microusd, job_key):
        requested = {"tokens": _amount(tokens, "tokens"),
                     "microusd": _amount(microusd, "microusd"), "jobs": 1}
        _key(job_key, "job_key")
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM reservations WHERE job_key = ?", (job_key,)).fetchone():
                raise DuplicateJob(f"Job already reserved: {job_key}")
            timestamp = self._timestamp()
            snapshot = self._summary(conn, timestamp)
            exceeded = [k for k in self.caps if
                        snapshot["used"][k] + snapshot["reserved"][k] + requested[k] > self.caps[k]]
            if exceeded:
                # Outstanding reservations carry over. A reset alone cannot
                # admit an oversized request or release an unresolved charge.
                fits_next_week = all(
                    snapshot["reserved"][k] + requested[k] <= self.caps[k] for k in self.caps
                )
                raise BudgetExceeded(
                    "Weekly budget exceeded: " + ", ".join(exceeded),
                    retry_at=snapshot["period_end"] if fits_next_week else None,
                )
            reservation_id = uuid4().hex
            conn.execute(
                "INSERT INTO reservations (id, job_key, period_start, reserved_tokens, "
                "reserved_microusd, status, created_at) VALUES (?, ?, ?, ?, ?, 'reserved', ?)",
                (reservation_id, job_key, snapshot["period_start"], tokens, microusd, timestamp.isoformat()),
            )
            return reservation_id

    def settle(self, reservation_id, tokens, microusd):
        _amount(tokens, "tokens")
        _amount(microusd, "microusd")
        _key(reservation_id, "reservation_id")
        with self._transaction() as conn:
            row = conn.execute("SELECT status FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown reservation")
            if row["status"] != "reserved":
                raise ValueError("Reservation already settled")
            conn.execute(
                "UPDATE reservations SET status = 'settled', actual_tokens = ?, "
                "actual_microusd = ?, settled_at = ? WHERE id = ?",
                (tokens, microusd, self._timestamp().isoformat(), reservation_id),
            )

    def fail_closed(self, reservation_id):
        """Charge the full reservation after an ambiguous request; safe to repeat."""
        _key(reservation_id, "reservation_id")
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown reservation")
            if row["status"] == "reserved":
                conn.execute(
                    "UPDATE reservations SET status = 'settled', actual_tokens = reserved_tokens, "
                    "actual_microusd = reserved_microusd, settled_at = ? WHERE id = ?",
                    (self._timestamp().isoformat(), reservation_id),
                )
