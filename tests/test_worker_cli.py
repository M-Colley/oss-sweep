"""CLI integration with real SQLite and synthetic, mocked model results."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import cli, diagnostics, providers
from oss_sweep.config import load_config
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import task_id, validate_task


class WorkerCLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "policy.toml"
        self.state = self.root / "state"
        readiness = patch.object(cli, "diagnose", return_value={
            "status": "ready", "ready_for_inference": True,
            "checks": [{"name": "test_setup", "status": "ok", "message": "Synthetic provider ready"}],
        })
        self.ready = readiness.start()
        self.addCleanup(readiness.stop)
        environment = patch.dict("os.environ", {"OPENAI_API_KEY": "synthetic-integration-key"})
        environment.start()
        self.addCleanup(environment.stop)

    def invoke(self, *args, human=False, json_side="before"):
        argv = ["--config", str(self.config), "--state-dir", str(self.state)]
        if not human and json_side == "before":
            argv.append("--json")
        argv.extend(map(str, args))
        if not human and json_side == "after":
            argv.append("--json")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        text = stdout.getvalue() or stderr.getvalue()
        return code, text if human else json.loads(text)

    def initialize(self, provider="ollama", **caps):
        args = ["init", "--provider", provider, "--model", "test-model"] if provider != "manual" else ["init"]
        if provider == "openai":
            args += ["--input-rate", "2", "--output-rate", "4"]
        for key, value in caps.items():
            args += ["--" + key.replace("_", "-"), str(value)]
        code, event = self.invoke(*args)
        self.assertEqual(code, 0, event)
        return event

    def fixtures(self, count=1):
        code, demo = self.invoke("demo")
        self.assertEqual(code, 0, demo)
        original = json.loads(Path(demo["task"]).read_text(encoding="utf-8"))
        self.proposal = Path(demo["result"]).read_text(encoding="utf-8")
        tasks, paths = [], []
        for index in range(count):
            task = deepcopy(original)
            task["objective"] += f" Independent test case {index}."
            task["id"] = task_id(task)
            validate_task(task)
            destination = self.root / f"task-{index}.json"
            destination.write_text(json.dumps(task), encoding="utf-8")
            tasks.append(task)
            paths.append(destination)
        return tasks, paths

    def budget(self):
        code, event = self.invoke("budget")
        self.assertEqual(code, 0, event)
        self.assertTrue((self.state / "budget.sqlite3").is_file())
        return event

    def enqueue(self, paths):
        code, event = self.invoke("enqueue", *paths)
        self.assertEqual(code, 0, event)
        self.assertTrue((self.state / "queue.sqlite3").is_file())
        return event

    def test_init_flags_save_model_and_budget_without_inference(self):
        with patch.object(providers, "complete") as model:
            self.initialize(weekly_tokens=56789, weekly_usd="2.25", weekly_jobs=3)
        model.assert_not_called()
        config = load_config(self.config)
        self.assertEqual(config["provider"]["kind"], "ollama")
        self.assertEqual(config["provider"]["model"], "test-model")
        self.assertEqual(self.budget()["caps"], {"tokens": 56789, "microusd": 2250000, "jobs": 3})

    def test_configure_preserves_caps_and_limits_and_resets_new_model_prices(self):
        self.initialize("openai", weekly_tokens=87654, weekly_usd="7.25", weekly_jobs=4)
        text = self.config.read_text(encoding="utf-8").replace("max_output_tokens = 4096", "max_output_tokens = 72")
        self.config.write_text(text, encoding="utf-8")
        before = load_config(self.config)
        code, changed = self.invoke("configure", "--model", "different-model")
        self.assertEqual(code, 0, changed)
        self.assertEqual(changed["status"], "configured")
        after = load_config(self.config)
        self.assertEqual(after["provider"]["model"], "different-model")
        self.assertEqual(after["budget"], before["budget"])
        self.assertEqual(after["limits"], before["limits"])
        self.assertEqual(after["provider"]["base_url"], "https://api.openai.com/v1")
        for field in ("input_per_million", "output_per_million"):
            self.assertEqual(Decimal(str(after["rates"][field])), 0)
        code, _ = self.invoke("configure", "--weekly-tokens", "90000", "--input-rate", "3", "--output-rate", "6")
        self.assertEqual(code, 0)
        final = load_config(self.config)
        self.assertEqual(final["limits"], before["limits"])
        self.assertEqual(final["budget"]["weekly_tokens"], 90000)
        self.assertEqual(Decimal(str(final["rates"]["input_per_million"])), 3)

    def test_demo_is_one_complete_command_without_config_network_or_model(self):
        with patch.object(cli, "GitHubClient") as github, patch.object(providers, "complete") as model:
            code, event = self.invoke("demo")
        self.assertEqual(code, 0, event)
        self.assertFalse(self.config.exists())
        github.assert_not_called()
        model.assert_not_called()
        self.ready.assert_not_called()
        self.assertEqual(event["calls_made"], 0)
        self.assertTrue(event["synthetic"])
        self.assertEqual(event["diff_check"]["status"], "matches_snapshot")
        report = json.loads(Path(event["report"]).read_text(encoding="utf-8"))
        self.assertEqual(report["tests"], "not_run")
        self.assertFalse(report["commands_executed"])
        self.assertTrue(Path(event["diff"]).is_file())
        self.assertFalse((self.state / "budget.sqlite3").exists())

    def test_json_flag_works_on_either_side_and_does_not_stick_for_humans(self):
        self.initialize()
        for side in ("before", "after"):
            code, event = self.invoke("budget", json_side=side)
            self.assertEqual(code, 0)
            self.assertIn("caps", event)
        code, text = self.invoke("budget", human=True)
        self.assertEqual(code, 0)
        self.assertIn("Local weekly budget", text)
        self.assertNotIn('"caps"', text)

    def test_enqueued_snapshot_survives_source_task_file_changes(self):
        self.initialize()
        tasks, paths = self.fixtures()
        self.enqueue(paths)
        paths[0].write_text('{"broken":"file changed after enqueue"}', encoding="utf-8")
        queued = TaskQueue(self.state / "queue.sqlite3").get(tasks[0]["id"])
        self.assertEqual(queued["task"], tasks[0])
        with patch.object(providers, "complete", return_value=providers.ProviderResult(self.proposal, 30, 10)) as model:
            code, event = self.invoke("worker")
        self.assertEqual(code, 0, event)
        self.assertEqual(event["results"][0]["status"], "completed")
        self.assertIn(tasks[0]["objective"], model.call_args.args[1])

    def test_worker_defaults_to_one_job_and_shares_exact_ledger_with_direct_review(self):
        self.initialize("openai")
        tasks, paths = self.fixtures(3)
        self.enqueue(paths[:2])
        with patch.object(providers, "complete", return_value=providers.ProviderResult(self.proposal, 40, 10)) as model:
            code, first = self.invoke("worker")
            self.assertEqual(code, 0, first)
            self.assertEqual(first["processed"], 1)
            self.assertEqual(first["counts"]["queued"], 1)
            self.assertEqual(first["counts"]["completed"], 1)
            self.assertEqual(self.budget()["used"], {"tokens": 50, "microusd": 120, "jobs": 1})
            code, direct = self.invoke("review", paths[2])
            self.assertEqual(code, 0, direct)
            self.assertEqual(self.budget()["used"]["jobs"], 2)
            code, second = self.invoke("worker")
            self.assertEqual(code, 0, second)
            self.assertEqual(second["counts"]["completed"], 2)
            self.assertEqual(model.call_count, 3)
        self.assertEqual(self.budget()["used"], {"tokens": 150, "microusd": 360, "jobs": 3})
        self.assertEqual(self.budget()["reserved"], {"tokens": 0, "microusd": 0, "jobs": 0})
        with closing(sqlite3.connect(self.state / "budget.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservations WHERE status = 'settled'").fetchone()[0], 3)
        report = json.loads(Path(first["results"][0]["report"]).read_text(encoding="utf-8"))
        self.assertEqual(report["task_id"], tasks[0]["id"])
        self.assertEqual(report["tests"], "not_run")

    def test_two_job_preview_aggregates_budget_without_claims_or_model_calls(self):
        self.initialize("openai", weekly_jobs=1)
        tasks, paths = self.fixtures(2)
        self.enqueue(paths)
        with patch.object(providers, "complete") as model:
            code, event = self.invoke("worker", "--max-jobs", "2", "--dry-run")
        self.assertEqual(code, 0, event)
        self.assertEqual(event["status"], "worker_preview")
        self.assertEqual(event["calls_made"], 0)
        self.assertEqual(len(event["tasks"]), 2)
        self.assertFalse(event["would_fit_budget"])
        for key in ("tokens", "microusd", "jobs"):
            self.assertEqual(event["totals"][key], sum(item["reservation_estimate"][key] for item in event["tasks"]))
        model.assert_not_called()
        self.ready.assert_not_called()
        queue = TaskQueue(self.state / "queue.sqlite3")
        for task in tasks:
            item = queue.get(task["id"])
            self.assertEqual(item["status"], "queued")
            self.assertIsNone(item["worker_id"])
        self.assertEqual(self.budget()["used"]["jobs"], 0)
        self.assertEqual(self.budget()["reserved"]["jobs"], 0)

    def test_budget_block_can_be_explicitly_retried_after_allowance_increase(self):
        self.initialize(weekly_tokens=1)
        tasks, paths = self.fixtures()
        self.enqueue(paths)
        with patch.object(providers, "complete", return_value=providers.ProviderResult(self.proposal, 40, 10)) as model:
            code, blocked = self.invoke("worker")
            self.assertEqual(code, 0, blocked)
            self.assertEqual(blocked["stop_reason"], "budget_exhausted")
            self.assertEqual(blocked["results"][0]["status"], "blocked")
            model.assert_not_called()
            self.assertEqual(self.budget()["used"]["jobs"], 0)
            self.assertEqual(self.invoke("configure", "--weekly-tokens", "200000")[0], 0)
            code, retried = self.invoke("queue", "retry", tasks[0]["id"])
            self.assertEqual(code, 0, retried)
            self.assertEqual(retried["task"]["status"], "queued")
            code, completed = self.invoke("worker")
            self.assertEqual(code, 0, completed)
            self.assertEqual(completed["results"][0]["status"], "completed")
            self.assertEqual(model.call_count, 1)
        self.assertEqual(self.budget()["used"]["tokens"], 50)

    def test_unknown_provider_failure_charges_once_and_is_never_auto_replayed(self):
        self.initialize("openai")
        tasks, paths = self.fixtures()
        self.enqueue(paths)
        code, preview = self.invoke("worker", "--dry-run")
        self.assertEqual(code, 0)
        reserved = preview["totals"]
        with patch.object(providers, "complete", side_effect=providers.ProviderError("Transport outcome unknown")) as model:
            code, failed = self.invoke("worker")
            self.assertEqual(code, 2, failed)
            self.assertEqual(failed["results"][0]["status"], "failed")
            self.assertEqual(self.budget()["used"], reserved)
            report = json.loads(Path(failed["results"][0]["report"]).read_text(encoding="utf-8"))
            self.assertEqual(report["usage"]["accounting"], "full_reservation_charged_usage_unknown")
            code, again = self.invoke("worker")
            self.assertEqual(code, 0, again)
            self.assertEqual(again["processed"], 0)
            self.assertEqual(model.call_count, 1)
        self.assertEqual(self.budget()["used"], reserved)
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").get(tasks[0]["id"])["status"], "failed")

    def test_provider_failure_stops_batch_and_leaves_other_tasks_for_explicit_run(self):
        self.initialize("openai")
        tasks, paths = self.fixtures(2)
        self.enqueue(paths)
        responses = [providers.ProviderError("Unknown remote outcome"), providers.ProviderResult(self.proposal, 40, 10)]
        with patch.object(providers, "complete", side_effect=responses) as model:
            code, first = self.invoke("worker", "--max-jobs", "2")
            self.assertEqual(code, 2, first)
            self.assertEqual(first["processed"], 1)
            self.assertEqual(first["results"][0]["id"], tasks[0]["id"])
            self.assertEqual(first["counts"]["failed"], 1)
            self.assertEqual(first["counts"]["queued"], 1)
            self.assertEqual(model.call_count, 1)
            charged = self.budget()["used"]
            code, second = self.invoke("worker")
            self.assertEqual(code, 0, second)
            self.assertEqual(second["results"][0]["id"], tasks[1]["id"])
            self.assertEqual(second["results"][0]["status"], "completed")
            self.assertEqual(model.call_count, 2)
        self.assertEqual(self.budget()["used"], {"tokens": charged["tokens"] + 50, "microusd": charged["microusd"] + 120, "jobs": 2})

    def test_prepare_enqueue_connects_a_saved_task_to_the_real_queue(self):
        self.initialize()
        tasks, _ = self.fixtures()
        with patch.object(cli, "prepare_task", return_value=tasks[0]) as prepare, patch.object(cli, "GitHubClient"), patch.object(providers, "complete") as model:
            code, event = self.invoke("prepare", "oss-sweep/demo", "--kind", "bugfix", "--objective", "Fix fractional averages", "--enqueue")
        self.assertEqual(code, 0, event)
        prepare.assert_called_once()
        model.assert_not_called()
        self.assertEqual(event["status"], "task_prepared")
        self.assertEqual(event["queue"]["id"], tasks[0]["id"])
        self.assertTrue(Path(event["task"]).is_file())
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").get(tasks[0]["id"])["task"], tasks[0])

    def test_readable_setup_failures_point_to_init_or_configure_without_demo_loop(self):
        code, missing = self.invoke("worker", human=True)
        self.assertEqual(code, 2)
        self.assertTrue(missing.strip().endswith("Next: python -m oss_sweep init"), missing)
        self.initialize("manual")
        with patch.object(cli, "diagnose", wraps=diagnostics.diagnose):
            code, manual = self.invoke("doctor", human=True)
        self.assertEqual(code, 2)
        self.assertIn("configure", manual)
        self.assertNotIn("Next: python -m oss_sweep demo", manual)
        self.assertNotIn("Next: python -m oss_sweep init", manual)


if __name__ == "__main__":
    unittest.main()
