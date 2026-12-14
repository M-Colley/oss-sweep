"""Measure the weekly summary used by reserve() in any local OSS Sweep checkout."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import platform
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss_sweep.budget import BudgetLedger  # noqa: E402

NOW = datetime(2026, 12, 14, tzinfo=UTC)
CURRENT = 500
HISTORICAL = 99_500


def fixture():
    today = NOW.isoformat()
    past = (NOW - timedelta(weeks=1)).isoformat()
    for n in range(HISTORICAL + CURRENT):
        stamp = past if n < HISTORICAL else today
        yield str(n), str(n), stamp, 30, 40, 3, 4, "settled", stamp, stamp
    for key, stamp in (("a", today), ("z", past), ("y", past)):
        yield key, key, stamp, 30, 40, None, None, "reserved", stamp, None


def measure(ledger, db):
    steps = 0

    def count():
        nonlocal steps
        steps += 1
        return 0

    snapshot = ledger._summary(db, NOW)
    if (
        snapshot["used"] != dict(tokens=3 * CURRENT, microusd=4 * CURRENT, jobs=CURRENT)
        or snapshot["reserved"] != dict(tokens=90, microusd=120, jobs=3)
        or [r["id"] for r in snapshot["outstanding_reservations"]] != ["y", "z", "a"]
    ):
        raise RuntimeError("Incorrect weekly accounting or reservation order")
    db.set_progress_handler(count, 1)
    try:
        ledger._summary(db, NOW)
    finally:
        db.set_progress_handler(None, 0)
    # Keep progress callback overhead out of the timing samples.
    times = []
    for _ in range(9):
        start = perf_counter_ns()
        ledger._summary(db, NOW)
        times.append((perf_counter_ns() - start) / 1e6)
    return {
        "python": platform.python_version(),
        "os": platform.system(),
        "sqlite": sqlite3.sqlite_version,
        "prior_settled": HISTORICAL,
        "current_settled": CURRENT,
        "outstanding": 3,
        "sqlite_progress_callbacks_interval_1": steps,
        "warm_median_ms": median(times),
        "samples_ms": times,
    }


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        ledger = BudgetLedger(Path(temp) / "budget.sqlite3", 10**8, 10**8, 10**6)
        with ledger._transaction() as db:
            db.executemany(
                "INSERT INTO reservations VALUES(?,?,?,?,?,?,?,?,?,?)", fixture()
            )
        with ledger._transaction() as db:
            print(json.dumps(measure(ledger, db), indent=2))
