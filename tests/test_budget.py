from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from oss_sweep.budget import BudgetExceeded, BudgetLedger, DuplicateJob


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "budget.sqlite3"
        self.time = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
        self.ledger = self.make_ledger()

    def tearDown(self):
        self.temp.cleanup()

    def make_ledger(self, **overrides):
        options = dict(weekly_tokens=100, weekly_microusd=1000, weekly_jobs=2, now=lambda: self.time)
        options.update(overrides)
        return BudgetLedger(self.path, **options)

    def test_settlement_releases_unused_reservation_and_records_jobs(self):
        rid = self.ledger.reserve(80, 800, "job")
        self.assertEqual(self.ledger.summary()["remaining"], dict(tokens=20, microusd=200, jobs=1))
        self.ledger.settle(rid, 30, 200)
        summary = self.ledger.summary()
        self.assertEqual(summary["used"], dict(tokens=30, microusd=200, jobs=1))
        self.assertEqual(summary["reserved"], dict(tokens=0, microusd=0, jobs=0))
        self.assertEqual(summary["remaining"], dict(tokens=70, microusd=800, jobs=1))
        self.assertEqual(summary["outstanding_reservations"], [])
        with self.assertRaises(ValueError):
            self.ledger.settle(rid, 0, 0)

    def test_ambiguous_calls_charge_full_reservation_idempotently(self):
        rid = self.ledger.reserve(70, 900, "ambiguous")
        self.ledger.fail_closed(rid)
        self.ledger.fail_closed(rid)
        self.assertEqual(self.ledger.summary()["used"], dict(tokens=70, microusd=900, jobs=1))
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve(0, 101, "too-expensive")

    def test_actual_usage_overrun_records_debt_and_blocks_even_zero_usage_job(self):
        rid = self.ledger.reserve(20, 200, "job")
        self.ledger.settle(rid, 120, 1200)
        summary = self.ledger.summary()
        self.assertEqual(summary["used"]["tokens"], 120)
        self.assertEqual(summary["remaining"]["tokens"], 0)
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve(0, 0, "next")

    def test_combined_overruns_above_sqlite_integer_range_still_block_work(self):
        first = self.ledger.reserve(1, 1, "one")
        second = self.ledger.reserve(1, 1, "two")
        maximum = 2**63 - 1
        self.ledger.settle(first, maximum, maximum)
        self.ledger.settle(second, 1, 2)
        self.assertEqual(
            self.ledger.summary()["used"],
            dict(tokens=maximum + 1, microusd=maximum + 2, jobs=2),
        )
        with self.assertRaises(BudgetExceeded):
            self.make_ledger(weekly_jobs=3).reserve(0, 0, "next")

    def test_existing_v1_ledger_keeps_history_and_order_on_reopen(self):
        ledger = self.make_ledger(weekly_jobs=10)
        old = [ledger.reserve(10, 100, key) for key in ("previous-a", "previous-b")]
        ledger.fail_closed(ledger.reserve(5, 50, "previous-unknown"))
        self.time += timedelta(weeks=1)
        current = ledger.reserve(20, 200, "current")
        ledger.fail_closed(ledger.reserve(30, 300, "current-unknown"))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP INDEX IF EXISTS reservations_pending")
            original = db.execute("SELECT * FROM reservations ORDER BY id").fetchall()

        for _ in range(2):
            ledger = self.make_ledger(weekly_jobs=10)
            summary = ledger.summary()
            self.assertEqual(summary["used"], dict(tokens=30, microusd=300, jobs=1))
            self.assertEqual(summary["reserved"], dict(tokens=40, microusd=400, jobs=3))
            self.assertEqual(
                [row["id"] for row in summary["outstanding_reservations"]],
                sorted(old) + [current],
            )
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertEqual(
                db.execute("SELECT * FROM reservations ORDER BY id").fetchall(),
                original,
            )
        with self.assertRaises(DuplicateJob):
            ledger.reserve(0, 0, "previous-unknown")
        with self.assertRaises(BudgetExceeded):
            ledger.reserve(31, 0, "over")
        ledger.settle(old[0], 3, 30)
        ledger.reserve(31, 0, "over")

    def test_reopened_summary_skips_settled_history(self):
        stamp = self.ledger.summary()["period_start"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX IF EXISTS reservations_pending")
            db.executemany(
                "INSERT INTO reservations VALUES(?,?,?,1,1,1,1,'settled',?,?)",
                ((str(i), str(i), stamp, stamp, stamp) for i in range(5000)),
            )
        self.time += timedelta(weeks=1)
        ledger = self.make_ledger()
        ledger.reserve(10, 20, "active")
        with ledger._transaction() as db:
            # Abort a scan of the 5,000 old rows. The indexed queries need
            # fewer than 100 SQLite steps for this fixture.
            db.set_progress_handler(lambda: 1, 5000)
            try:
                summary = ledger._summary(db, self.time)
            finally:
                db.set_progress_handler(None, 0)
        self.assertEqual(summary["remaining"], dict(tokens=90, microusd=980, jobs=1))

    def test_pending_reservations_carry_over_until_settlement(self):
        ledger = self.make_ledger(weekly_jobs=1)
        rid = ledger.reserve(80, 800, "previous-week")
        original_start = ledger.summary()["period_start"]
        self.time += timedelta(days=7)
        snapshot = ledger.summary()
        self.assertNotEqual(snapshot["period_start"], original_start)
        self.assertEqual(snapshot["reserved"], dict(tokens=80, microusd=800, jobs=1))
        with self.assertRaises(BudgetExceeded):
            ledger.reserve(0, 0, "new-week")
        ledger.settle(rid, 60, 600)
        self.assertEqual(ledger.summary()["remaining"], dict(tokens=100, microusd=1000, jobs=1))
        ledger.reserve(100, 1000, "new-week")
        with self.assertRaises(DuplicateJob):
            ledger.reserve(0, 0, "previous-week")
        self.time -= timedelta(days=7)
        self.assertEqual(ledger.summary()["used"], dict(tokens=60, microusd=600, jobs=1))

    def test_two_connections_cannot_oversubscribe_same_budget(self):
        other = self.make_ledger()
        barrier = threading.Barrier(2)

        def reserve(ledger, key):
            barrier.wait(timeout=5)
            try:
                ledger.reserve(70, 700, key)
                return "reserved"
            except BudgetExceeded:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(reserve, self.ledger, "one")
            second = pool.submit(reserve, other, "two")
            self.assertCountEqual([first.result(), second.result()], ["reserved", "blocked"])
        self.assertEqual(self.ledger.summary()["reserved"]["tokens"], 70)

    def test_job_cap_and_unique_keys_are_persistent(self):
        rid = self.ledger.reserve(0, 0, "one")
        self.ledger.settle(rid, 0, 0)
        self.make_ledger().reserve(0, 0, "two")
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve(0, 0, "three")
        with self.assertRaises(DuplicateJob):
            self.make_ledger().reserve(0, 0, "one")

    def test_invalid_amounts_and_naive_clock_are_rejected(self):
        for invalid in (-1, True, 1.5, "1", 2**63):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.make_ledger(weekly_tokens=invalid)
                with self.assertRaises(ValueError):
                    self.ledger.reserve(invalid, 0, "bad")
                with self.assertRaises(ValueError):
                    self.ledger.reserve(0, invalid, "bad")
        with self.assertRaises(ValueError):
            self.make_ledger(now=lambda: datetime(2026, 11, 12))
        with self.assertRaises(ValueError):
            self.ledger.reserve(0, 0, " ")
        self.assertEqual(self.ledger.summary()["reserved"]["jobs"], 0)

    def test_unknown_reservation_and_unrelated_database_are_rejected(self):
        with self.assertRaises(ValueError):
            self.ledger.settle("missing", 0, 0)
        with self.assertRaises(ValueError):
            self.ledger.fail_closed("missing")
        path = Path(self.temp.name) / "unrelated.sqlite3"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE important_data (value TEXT)")
            conn.commit()
        with self.assertRaises(ValueError):
            BudgetLedger(path, 100, 1000, 2)
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("important_data",)])


if __name__ == "__main__":
    unittest.main()
