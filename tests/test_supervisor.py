"""Offline scheduling tests using real queue, ledger, result files and CLI."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from oss_sweep import cli, providers, supervisor
from oss_sweep.budget import BudgetLedger
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import task_id


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = root / "state"
        self.config = root / "policy.toml"
        self.queue = TaskQueue(self.state / "queue.sqlite3")
        self.now = datetime(2026, 12, 13, 23, 59, tzinfo=timezone.utc)
        self.enterContext(
            patch.object(supervisor, "_now", side_effect=lambda: self.now)
        )
        self.enterContext(
            patch.object(BudgetLedger, "_timestamp", side_effect=lambda: self.now)
        )
        self.enterContext(
            patch.object(cli, "diagnose", return_value={"ready_for_inference": True})
        )
        self.model = self.enterContext(patch.object(providers, "complete"))
        self.invoke(
            "init",
            "--provider",
            "ollama",
            "--model",
            "fake",
            "--weekly-tokens",
            "500000",
        )
        demo = self.invoke("demo")
        self.task = json.loads(Path(demo["task"]).read_text(encoding="utf-8"))
        self.good = providers.ProviderResult(
            Path(demo["result"]).read_text(encoding="utf-8"), 12, 3
        )
        self.model.return_value = self.good

    def invoke(self, *args, code=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = cli.main(
                [
                    "--json",
                    "--config",
                    str(self.config),
                    "--state-dir",
                    str(self.state),
                    *args,
                ]
            )
        self.assertEqual(status, code, output.getvalue())
        return json.loads(output.getvalue())

    def add(self, index=0):
        task = {**self.task, "objective": f"Fix rounding case {index}."}
        task["id"] = task_id(task)
        self.queue.enqueue(task)
        return task["id"]

    def test_weekly_budget_wait_survives_process_restart(self):
        self.invoke("configure", "--weekly-jobs", "1")
        first, second = self.add(), self.add(1)
        event = self.invoke("supervise")
        self.assertEqual(event["stop_reason"], "budget_wait")
        self.assertEqual(self.queue.get(first)["status"], "completed")
        self.assertEqual(self.queue.get(second)["status"], "blocked")
        self.assertEqual(self.invoke("supervise")["processed"], 0)
        self.assertEqual(self.model.call_count, 1)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.invoke("supervise")["results"][0]["id"], second)
        self.assertEqual(self.queue.get(second)["status"], "completed")
        self.assertEqual(self.invoke("budget")["used"]["jobs"], 1)
        self.assertEqual(self.model.call_count, 2)

    def test_oversized_request_needs_intervention_without_inference(self):
        self.invoke("configure", "--weekly-tokens", "10")
        task = self.add()
        event = self.invoke("supervise", code=3)
        self.assertEqual(event["attention"], [task])
        self.assertEqual(self.queue.get(task)["status"], "blocked")
        self.now += timedelta(days=8)
        self.assertEqual(self.invoke("supervise")["processed"], 0)
        self.model.assert_not_called()

    def test_rate_limit_wait_uses_response_delay_and_fresh_charged_attempt(self):
        task = self.add()
        self.model.side_effect = [
            providers.ProviderError("rate limited", retry_after_seconds=1800),
            self.good,
        ]
        first = self.invoke("supervise")
        self.assertEqual(first["stop_reason"], "provider_limit")
        self.assertEqual(self.queue.get(task)["status"], "blocked")
        self.now += timedelta(minutes=29)
        self.assertEqual(self.invoke("supervise", "--resume")["processed"], 0)
        self.assertEqual(self.model.call_count, 1)
        self.now += timedelta(minutes=1)
        second = self.invoke("supervise")
        self.assertEqual(second["results"][0]["attempt"], "rate-retry-1")
        self.assertEqual(self.queue.get(task)["status"], "completed")
        self.assertEqual(self.model.call_count, 2)
        self.assertNotEqual(
            first["results"][0]["report"], second["results"][0]["report"]
        )
        self.assertTrue(Path(first["results"][0]["report"]).is_file())
        self.assertEqual(
            len(list((self.state / "results" / task).glob("*/report.json"))), 2
        )

    def test_repeated_rate_limits_stop_dispatch_and_preserve_each_charge(self):
        task = self.add()
        self.add(1)
        self.model.side_effect = providers.ProviderError(
            "rate limited", retry_after_seconds=1
        )
        self.assertEqual(self.invoke("supervise")["stop_reason"], "provider_limit")
        self.now += timedelta(minutes=15)
        self.assertEqual(self.invoke("supervise")["stop_reason"], "provider_limit")
        self.now += timedelta(minutes=59)
        self.assertEqual(self.invoke("supervise")["processed"], 0)
        self.now += timedelta(minutes=1)
        self.assertEqual(
            self.invoke("supervise", code=2)["stop_reason"], "provider_stop"
        )
        self.assertEqual(self.invoke("supervise", code=2)["processed"], 0)
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(self.queue.get(task)["status"], "failed")
        files = list((self.state / "results" / task).glob("*/report.json"))
        self.assertEqual(len(files), 3)
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                data["usage"]["accounting"], "full_reservation_charged_usage_unknown"
            )

    def test_cancelled_wait_does_not_replay_or_lose_provider_cooldown(self):
        first, second = self.add(), self.add(1)
        self.model.side_effect = [
            providers.ProviderError("rate limited", retry_after_seconds=0),
            self.good,
        ]
        self.invoke("supervise")
        self.queue.cancel(first)
        self.assertEqual(self.invoke("supervise")["processed"], 0)
        self.now += timedelta(minutes=15)
        self.assertEqual(self.invoke("supervise")["results"][0]["id"], second)
        self.assertEqual(self.queue.get(first)["status"], "cancelled")
        self.assertEqual(self.model.call_count, 2)

    def test_route_change_cannot_move_a_deferred_request_to_another_model(self):
        task = self.add()
        self.model.side_effect = providers.ProviderError(
            "rate limited", retry_after_seconds=0
        )
        self.invoke("supervise")
        self.now += timedelta(hours=1)
        self.invoke("configure", "--model", "other")
        self.assertEqual(
            self.invoke("supervise", code=2)["stop_reason"], "route_changed"
        )
        self.assertEqual(self.queue.get(task)["status"], "blocked")
        self.assertEqual(self.model.call_count, 1)

    def test_crash_recovery_quarantines_only_supervised_claims_and_keeps_reservation(
        self,
    ):
        abandoned, active, next_task = self.add(), self.add(1), self.add(2)
        self.queue.claim(supervisor._OWNER)
        self.queue.claim("interactive")
        ledger = BudgetLedger(self.state / "budget.sqlite3", 500000, 0, 10)
        reservation = ledger.reserve(100, 0, f"{abandoned}:ollama:fake:first")
        event = self.invoke("supervise", code=3)
        self.assertEqual(event["attention"], [abandoned])
        self.assertEqual(self.queue.get(abandoned)["status"], "needs_review")
        self.assertEqual(self.queue.get(active)["status"], "running")
        self.assertEqual(self.queue.get(next_task)["status"], "completed")
        self.assertEqual(
            ledger.summary()["outstanding_reservations"][0]["id"], reservation
        )
        self.assertEqual(self.invoke("supervise")["processed"], 0)
        self.assertEqual(self.model.call_count, 1)

    def test_ambiguous_failure_stops_queue_until_resume_and_never_retries(self):
        first, second = self.add(), self.add(1)
        self.model.side_effect = [providers.ProviderError("uncertain"), self.good]
        self.assertEqual(
            self.invoke("supervise", code=2)["stop_reason"], "provider_stop"
        )
        self.assertEqual(self.invoke("supervise", code=2)["processed"], 0)
        self.assertEqual(
            self.invoke("supervise", "--resume")["results"][0]["id"], second
        )
        self.assertEqual(self.queue.get(first)["status"], "failed")
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.invoke("budget")["used"]["jobs"], 2)

    def test_overlapping_invocation_does_not_touch_live_claims(self):
        task = self.add()
        with supervisor._exclusive(self.state) as locked:
            self.assertTrue(locked)
            self.queue.claim(supervisor._OWNER)
            self.assertEqual(self.invoke("supervise")["status"], "supervisor_busy")
            self.assertEqual(self.queue.get(task)["status"], "running")
        self.model.assert_not_called()


class ProviderSignalTests(unittest.TestCase):
    def test_only_http_429_sets_a_redacted_retry_signal(self):
        for code, value, expected in (
            (429, "3600", 3600),
            (429, "invalid", 0),
            (429, "999999999", None),
            (503, "3600", None),
        ):
            error = HTTPError(
                "http://private", code, "sensitive", {"Retry-After": value}, None
            )
            with (
                self.subTest(code=code, value=value),
                patch.object(providers, "build_opener") as factory,
            ):
                factory.return_value.open.side_effect = error
                with self.assertRaises(providers.ProviderError) as caught:
                    providers._post("http://localhost", {}, {}, 1)
                self.assertEqual(caught.exception.retry_after_seconds, expected)
                self.assertNotIn("sensitive", str(caught.exception))
                factory.return_value.open.assert_called_once()

    def test_http_date_is_respected(self):
        expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        seconds = providers._retry_after(format_datetime(expiry, usegmt=True))
        self.assertTrue(3595 <= seconds <= 3600)

    def test_independent_system_instructions_reach_both_adapters(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "synthetic"}):
            for kind in ("ollama", "openai"):
                with patch.object(
                    providers, "_post", side_effect=providers.ProviderError("demo")
                ) as send:
                    with self.assertRaises(providers.ProviderError):
                        providers.complete(
                            {"kind": kind, "model": "test"},
                            "review",
                            100,
                            system_prompt="audit",
                        )
                    body = send.call_args.args[1]
                    self.assertEqual(
                        body["instructions"]
                        if kind == "openai"
                        else body["messages"][0]["content"],
                        "audit",
                    )
