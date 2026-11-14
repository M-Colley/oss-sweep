from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from oss_sweep.budget import BudgetLedger
from oss_sweep.queue import MAX_RESULT_BYTES, TaskQueue
from oss_sweep.tasks import task_id


def example_task(number=0):
    source = "def answer():\n    return 42\n"
    raw = source.encode()
    task = {"schema_version": 1, "repository": "example/repository", "base_sha": "a" * 40,
            "kind": "bugfix", "target": "", "objective": f"Fix reproducible regression {number}",
            "created_at": "2026-11-12T00:00:00+00:00",
            "files": [{"path": "answer.py", "content": source,
                       "blob_sha": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()}]}
    task["id"] = task_id(task)
    return task


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "queue.sqlite3"
        self.queue = TaskQueue(self.path)

    def test_duplicate_enqueue_retains_original_immutable_snapshot_and_state(self):
        original = example_task()
        self.assertFalse(self.queue.enqueue(original)["already_present"])
        same_identity = json.loads(json.dumps(original))
        same_identity["created_at"] = "2026-11-13T00:00:00+00:00"
        self.assertTrue(self.queue.enqueue(same_identity)["already_present"])
        original["objective"] = "Changed mutable caller input"
        original["files"][0]["content"] = "changed"
        claim = TaskQueue(self.path).claim("worker")
        self.assertEqual(claim["task"]["created_at"], "2026-11-12T00:00:00+00:00")
        self.assertEqual(claim["task"]["objective"], "Fix reproducible regression 0")
        self.queue.finish(claim["id"], "worker", "completed", result={"report": "C:/results/report.json"})
        duplicate = self.queue.enqueue(same_identity)
        self.assertEqual(duplicate["status"], "completed")
        self.assertEqual(self.queue.list()[0]["result"], "C:/results/report.json")
        self.assertEqual(self.queue.get(claim["id"])["result"], {"report": "C:/results/report.json"})

    def test_fifo_claims_are_persistent_and_never_replay_running_tasks(self):
        tasks = [example_task(index) for index in range(3)]
        for task in tasks:
            self.queue.enqueue(task)
        self.assertEqual([self.queue.claim(f"worker-{index}")["id"] for index in range(3)],
                         [task["id"] for task in tasks])
        reopened = TaskQueue(self.path)
        self.assertIsNone(reopened.claim("another-worker"))
        self.assertEqual([row["status"] for row in reopened.list()], ["running"] * 3)
        self.assertEqual(reopened.counts()["running"], 3)
        self.assertEqual(reopened.counts()["queued"], 0)

    def test_concurrent_connections_cannot_claim_the_same_task(self):
        task = example_task()
        self.queue.enqueue(task)
        other = TaskQueue(self.path)
        barrier = threading.Barrier(2)

        def claim(queue, worker):
            barrier.wait(timeout=5)
            return queue.claim(worker)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(claim, self.queue, "one")
            second = pool.submit(claim, other, "two")
            claims = [first.result(), second.result()]
        successful = [claim for claim in claims if claim is not None]
        self.assertEqual(len(successful), 1)
        self.assertEqual(successful[0]["id"], task["id"])

    def test_only_current_running_owner_can_finish(self):
        task = example_task()
        self.queue.enqueue(task)
        self.queue.claim("owner")
        with self.assertRaises(ValueError):
            self.queue.finish(task["id"], "stranger", "completed")
        self.queue.finish(task["id"], "owner", "completed")
        with self.assertRaises(ValueError):
            self.queue.finish(task["id"], "owner", "failed")
        self.assertEqual(self.queue.list()[0]["status"], "completed")

    def test_recovery_requires_review_and_cannot_auto_retry_or_accept_stale_worker(self):
        task = example_task()
        self.queue.enqueue(task)
        self.queue.claim("crashed")
        recovered = self.queue.recover(task["id"])
        self.assertEqual(recovered["status"], "needs_review")
        self.assertIn("spend are unknown", recovered["error"])
        self.assertIsNone(self.queue.claim("replacement"))
        with self.assertRaises(ValueError):
            self.queue.finish(task["id"], "crashed", "completed")
        with self.assertRaises(ValueError):
            self.queue.requeue(task["id"])
        self.assertEqual(self.queue.enqueue(task)["status"], "needs_review")

    def test_requeue_only_allows_confirmed_pre_inference_states(self):
        for index, status in enumerate(("blocked", "interrupted")):
            task = example_task(index)
            self.queue.enqueue(task)
            self.queue.claim("worker")
            self.queue.finish(task["id"], "worker", status, error="Provider was not called")
            queued = self.queue.requeue(task["id"])
            self.assertEqual(queued["status"], "queued")
            self.assertIsNone(queued["worker_id"])
            self.assertIsNone(queued["error"])
            with self.assertRaises(ValueError):
                self.queue.requeue(task["id"])
            self.queue.cancel(task["id"])
        for index, status in enumerate(("failed", "completed", "needs_review"), start=2):
            task = example_task(index)
            self.queue.enqueue(task)
            self.queue.claim("worker")
            self.queue.finish(task["id"], "worker", status)
            with self.assertRaises(ValueError):
                self.queue.requeue(task["id"])
            self.assertEqual(self.queue.enqueue(task)["status"], status)

    def test_cancel_refuses_running_and_completed_work(self):
        first, second = example_task(), example_task(1)
        self.queue.enqueue(first)
        self.queue.enqueue(second)
        self.assertEqual(self.queue.cancel(second["id"])["status"], "cancelled")
        self.queue.claim("worker")
        with self.assertRaises(ValueError):
            self.queue.cancel(first["id"])
        self.queue.finish(first["id"], "worker", "completed")
        with self.assertRaises(ValueError):
            self.queue.cancel(first["id"])
        self.assertIsNone(self.queue.claim("next"))

    def test_invalid_inputs_and_oversized_results_leave_running_state_intact(self):
        task = example_task()
        self.queue.enqueue(task)
        for worker in ("", " ", "x" * 81, "worker\n", "worker-\u00e9", True):
            with self.subTest(worker=worker), self.assertRaises(ValueError):
                self.queue.claim(worker)
        self.queue.claim("worker")
        for result in ([], {"huge": "x" * MAX_RESULT_BYTES}, {"non_json": float("nan")}, {"report": 42}):
            with self.subTest(result_type=type(result).__name__), self.assertRaises(ValueError):
                self.queue.finish(task["id"], "worker", "completed", result=result)
        for error in ("x" * 4097, "\x1b[31munsafe", 3):
            with self.subTest(error_type=type(error).__name__), self.assertRaises(ValueError):
                self.queue.finish(task["id"], "worker", "failed", error=error)
        for limit in (True, 0, 1001, "1"):
            with self.assertRaises(ValueError):
                self.queue.list(limit)
        self.assertEqual(self.queue.list()[0]["status"], "running")
        invalid = example_task(3)
        invalid["files"][0]["content"] = "tampered"
        with self.assertRaises(ValueError):
            self.queue.enqueue(invalid)

    def test_unrelated_budget_and_future_schema_are_rejected_without_mutation(self):
        budget_path = Path(self.temp.name) / "budget.sqlite3"
        budget = BudgetLedger(budget_path, 100, 1000, 1)
        with self.assertRaises(ValueError):
            TaskQueue(budget_path)
        self.assertEqual(budget.summary()["caps"]["tokens"], 100)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA user_version = 2")
        with self.assertRaises(ValueError):
            TaskQueue(self.path)
        unrelated = Path(self.temp.name) / "unrelated.sqlite3"
        with closing(sqlite3.connect(unrelated)) as conn:
            conn.execute("CREATE TABLE important_data (value TEXT)")
        with self.assertRaises(ValueError):
            TaskQueue(unrelated)
        with closing(sqlite3.connect(unrelated)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("important_data",)])


if __name__ == "__main__":
    unittest.main()
