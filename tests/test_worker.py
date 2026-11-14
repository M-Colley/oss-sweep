import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from oss_sweep.budget import BudgetExceeded, DuplicateJob
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import task_id
from oss_sweep.worker import run_worker


class FixtureQueue:
    """Minimal persistent-state contract; queue storage has separate tests."""

    def __init__(self, count=0):
        self.jobs = [{"id": f"task-{index}", "task": {"index": index}, "status": "queued"}
                     for index in range(count)]
        self.claims = []

    def claim(self, owner):
        self.claims.append(owner)
        for job in self.jobs:
            if job["status"] == "queued":
                job.update(status="running", owner=owner)
                return {"id": job["id"], "task": job["task"]}
        return None

    def finish(self, task_id, owner, status, result=None, error=None):
        job = next(job for job in self.jobs if job["id"] == task_id)
        if job["status"] != "running" or job["owner"] != owner:
            raise AssertionError("Finishing an unclaimed task")
        job.update(status=status, result=result, error=error)

    def counts(self):
        return {status: sum(job["status"] == status for job in self.jobs)
                for status in ("queued", "running", "completed", "blocked", "failed", "needs_review")}


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


class WorkerTests(unittest.TestCase):
    def run_worker(self, queue, runner, **kwargs):
        timer = FakeClock()
        kwargs.setdefault("clock", timer)
        kwargs.setdefault("sleep", timer.sleep)
        kwargs.setdefault("worker_id", "test-worker")
        return run_worker(queue, runner, **kwargs)

    def enqueue_real_tasks(self, queue, count):
        raw = b"value = 1\n"
        digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        tasks = []
        for index in range(count):
            task = {"schema_version": 1, "repository": "owner/example", "base_sha": "a" * 40,
                    "kind": "bugfix", "target": "", "objective": f"Fix regression case {index}",
                    "files": [{"path": "src/value.py", "content": raw.decode(), "blob_sha": digest}]}
            task["id"] = task_id(task)
            queue.enqueue(task)
            tasks.append(task)
        return tasks

    def test_real_queue_preserves_batch_limit_and_blocked_jobs_across_worker_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = TaskQueue(path)
            tasks = self.enqueue_real_tasks(queue, 3)
            first = self.run_worker(queue, Mock(return_value=(0, {"report": "/reports/first.json"})), max_jobs=1)
            self.assertEqual(first["counts"]["queued"], 2)
            queue = TaskQueue(path)
            blocked = self.run_worker(queue, Mock(side_effect=BudgetExceeded("limit")), max_jobs=3)
            self.assertEqual(blocked["stop_reason"], "budget_exhausted")
            self.assertEqual(queue.get(tasks[1]["id"])["status"], "blocked")
            queue = TaskQueue(path)
            last_runner = Mock(return_value=(0, {}))
            last = self.run_worker(queue, last_runner, max_jobs=3)
            last_runner.assert_called_once_with(tasks[2])
            self.assertEqual(last["counts"]["completed"], 2)
            self.assertEqual(last["counts"]["blocked"], 1)

    def test_real_queue_keeps_interrupted_inference_out_of_future_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = TaskQueue(path)
            tasks = self.enqueue_real_tasks(queue, 2)
            self.run_worker(queue, Mock(side_effect=KeyboardInterrupt()), max_jobs=2)
            self.assertEqual(TaskQueue(path).get(tasks[0]["id"])["status"], "needs_review")
            resumed = Mock(return_value=(0, {}))
            result = self.run_worker(TaskQueue(path), resumed, max_jobs=2)
            resumed.assert_called_once_with(tasks[1])
            self.assertEqual(result["counts"]["needs_review"], 1)
            self.assertEqual(result["counts"]["completed"], 1)

    def test_serial_job_limit_leaves_remaining_jobs_queued(self):
        queue = FixtureQueue(3)
        calls = []

        def runner(task):
            calls.append(task["index"])
            self.assertEqual(queue.counts()["running"], 1)
            return 0, {"report": f"/reports/task-{task['index']}.json"}

        result = self.run_worker(queue, runner, max_jobs=2)
        self.assertEqual(calls, [0, 1])
        self.assertEqual(result["processed"], 2)
        self.assertEqual(result["stop_reason"], "max_jobs")
        self.assertEqual(result["counts"]["queued"], 1)
        self.assertEqual(result["counts"]["completed"], 2)
        self.assertEqual(result["results"][0]["report"], "/reports/task-0.json")

    def test_budget_exhaustion_blocks_claim_and_never_replays_it_automatically(self):
        queue = FixtureQueue(3)
        first_runner = Mock(side_effect=BudgetExceeded("private budget details"))
        result = self.run_worker(queue, first_runner, max_jobs=3)
        self.assertEqual(result["stop_reason"], "budget_exhausted")
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(result["counts"]["queued"], 2)
        first_runner.assert_called_once_with({"index": 0})
        self.assertNotIn("private budget details", json.dumps(result))
        resumed = Mock(return_value=(0, {}))
        second = self.run_worker(queue, resumed, max_jobs=3)
        self.assertEqual([call.args[0]["index"] for call in resumed.call_args_list], [1, 2])
        self.assertEqual(second["stop_reason"], "queue_empty")
        self.assertEqual(second["counts"]["blocked"], 1)

    def test_provider_failure_and_invalid_proposal_get_distinct_terminal_states(self):
        queue = FixtureQueue(2)
        runner = Mock(side_effect=[(2, {"status": "provider_error"}), (3, {"status": "invalid_patch"})])
        result = self.run_worker(queue, runner, max_jobs=2)
        self.assertEqual(result["stop_reason"], "provider_error")
        self.assertEqual([entry["status"] for entry in result["results"]], ["failed"])
        self.assertEqual(queue.counts()["queued"], 1)
        self.assertEqual(runner.call_count, 1)
        resumed = self.run_worker(queue, runner, max_jobs=2)
        self.assertEqual([entry["status"] for entry in resumed["results"]], ["needs_review"])
        self.assertEqual(queue.jobs[0]["result"], {"status": "provider_error"})
        self.assertEqual(queue.jobs[1]["result"], {"status": "invalid_patch"})
        replay = Mock()
        self.assertEqual(self.run_worker(queue, replay)["stop_reason"], "queue_empty")
        replay.assert_not_called()

    def test_duplicate_accounted_attempt_needs_review_without_retry(self):
        queue = FixtureQueue(2)
        runner = Mock(side_effect=[DuplicateJob("sensitive ledger identifier"), (0, {})])
        result = self.run_worker(queue, runner, max_jobs=2)
        self.assertEqual([item["status"] for item in result["results"]], ["needs_review", "completed"])
        self.assertIn("already accounted", result["results"][0]["error"])
        self.assertNotIn("sensitive ledger identifier", json.dumps(result))
        self.assertEqual(runner.call_count, 2)

    def test_interrupt_after_claim_is_uncertain_and_cannot_be_replayed(self):
        queue = FixtureQueue(2)
        interrupted = Mock(side_effect=KeyboardInterrupt())
        result = self.run_worker(queue, interrupted, max_jobs=2)
        self.assertEqual(result["stop_reason"], "interrupted")
        self.assertEqual(result["processed"], 1)
        self.assertEqual(queue.jobs[0]["status"], "needs_review")
        self.assertIn("may have started", result["results"][0]["error"])
        resumed = Mock(return_value=(0, {}))
        self.run_worker(queue, resumed, max_jobs=2)
        resumed.assert_called_once_with({"index": 1})

    def test_unexpected_sensitive_exception_is_sanitized(self):
        queue = FixtureQueue(1)
        result = self.run_worker(queue, Mock(side_effect=RuntimeError("Bearer secret-api-key; raw provider response")))
        serialized = json.dumps(result) + json.dumps(queue.jobs)
        self.assertNotIn("secret-api-key", serialized)
        self.assertNotIn("raw provider response", serialized)
        self.assertEqual(queue.jobs[0]["status"], "needs_review")
        self.assertIn("may have occurred", result["results"][0]["error"])

    def test_empty_nonwatch_queue_returns_without_sleep_or_runner(self):
        queue = FixtureQueue()
        runner = Mock()
        sleep = Mock(side_effect=AssertionError("Unexpected sleep"))
        result = self.run_worker(queue, runner, max_jobs=2, sleep=sleep)
        self.assertEqual(result["stop_reason"], "queue_empty")
        self.assertEqual(result["processed"], 0)
        runner.assert_not_called()
        sleep.assert_not_called()

    def test_watch_polls_with_positive_bounded_sleeps_until_deadline(self):
        queue = FixtureQueue()
        timer = FakeClock()
        runner = Mock()
        result = self.run_worker(queue, runner, watch=True, poll_seconds=5, max_seconds=12,
                                 clock=timer, sleep=timer.sleep)
        self.assertEqual(result["stop_reason"], "time_limit")
        self.assertEqual(timer.sleeps, [5, 5, 2])
        self.assertEqual(len(queue.claims), 3)
        runner.assert_not_called()

    def test_time_limit_prevents_new_dispatch_after_a_long_inference(self):
        queue = FixtureQueue(2)
        timer = FakeClock()

        def runner(task):
            timer.now = 20
            return 0, {}

        result = self.run_worker(queue, runner, max_jobs=2, max_seconds=10, clock=timer, sleep=timer.sleep)
        self.assertEqual(result["stop_reason"], "time_limit")
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["counts"]["queued"], 1)
        self.assertIn("cannot terminate remote inference", result["note"])

    def test_interrupt_during_claim_or_watch_sleep_exits_without_inference(self):
        queue = FixtureQueue()
        queue.claim = Mock(side_effect=KeyboardInterrupt())
        runner = Mock()
        result = self.run_worker(queue, runner)
        self.assertEqual(result["stop_reason"], "interrupted")
        self.assertEqual(result["processed"], 0)
        result = self.run_worker(FixtureQueue(), runner, watch=True, sleep=Mock(side_effect=KeyboardInterrupt()))
        self.assertEqual(result["stop_reason"], "interrupted")
        runner.assert_not_called()

    def test_invalid_dispatch_and_polling_limits_fail_before_claiming(self):
        queue = Mock()
        runner = Mock()
        cases = [{"max_jobs": value} for value in (0, 1001, True, 1.5)]
        cases += [{"watch": value} for value in (1, "yes", None)]
        cases += [{name: value} for name in ("poll_seconds", "max_seconds")
                  for value in (0, -1, True, "5", float("nan"), float("inf"))]
        cases += [{"poll_seconds": 61}, {"max_seconds": 86401}]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_worker(queue, runner, **kwargs)
        queue.claim.assert_not_called()
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
