from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import cli, providers
from oss_sweep.github import DesignAgreementError, GitHubError
from oss_sweep.tasks import build_prompt


class CLITests(unittest.TestCase):
    def test_console_entrypoint_rejects_unsupported_python_before_parsing_or_writing(self):
        unsupported = self.root / "unsupported-runtime"
        config, state = unsupported / "policy.toml", unsupported / "state"
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("sys.version_info", (3, 12, 0)), redirect_stdout(stdout), redirect_stderr(stderr), patch.object(cli, "_parser") as parser:
            code = cli.main(["--json", "--config", str(config), "--state-dir", str(state), "init"])
        self.assertEqual(code, 2)
        parser.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("requires Python 3.13 or newer", stderr.getvalue())
        self.assertIn("Select a supported interpreter or activate its virtual environment", stderr.getvalue())
        self.assertFalse(config.exists())
        self.assertFalse(state.exists())
        self.assertFalse(unsupported.exists())

    def test_module_rejects_unsupported_python_before_starting_a_command(self):
        error = io.StringIO()
        with patch("sys.version_info", (3, 12, 0)), redirect_stderr(error), patch.object(cli, "main") as command:
            with self.assertRaises(SystemExit) as stopped:
                runpy.run_module("oss_sweep", run_name="__main__")
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("requires Python 3.13 or newer", error.getvalue())
        command.assert_not_called()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "policy.toml"
        self.state = self.root / "state"
        self.assertEqual(self.invoke("init")[0], 0)
        code, demo = self.invoke("demo")
        self.assertEqual(code, 0)
        self.task_path, self.result_path = Path(demo["task"]), Path(demo["result"])
        self.task = json.loads(self.task_path.read_text(encoding="utf-8"))
        self.result = self.result_path.read_text(encoding="utf-8")

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--json", "--config", str(self.config), "--state-dir", str(self.state), *map(str, args)])
        output = stdout.getvalue() or stderr.getvalue()
        return code, json.loads(output)

    def test_monitor_can_include_drafts(self):
        with patch.object(cli, "monitor_pull_requests", return_value={"status": "ok"}) as monitor:
            code, result = self.invoke("monitor", "--include-drafts")
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(monitor.call_args.kwargs["include_drafts"])

    def configure_provider(self, kind="ollama", **replacements):
        text = self.config.read_text(encoding="utf-8")
        text = text.replace('kind = "manual"', f'kind = "{kind}"')
        text = text.replace('model = ""', 'model = "test-model"')
        text = text.replace("max_output_tokens = 4096", "max_output_tokens = 64")
        if kind == "openai":
            text = text.replace('base_url = "http://127.0.0.1:11434"', 'base_url = "https://api.openai.com/v1"')
            text = text.replace('input_per_million = "0"', 'input_per_million = "2"')
            text = text.replace('output_per_million = "0"', 'output_per_million = "4"')
        for before, after in replacements.items():
            text = text.replace(before, after)
        self.config.write_text(text, encoding="utf-8")

    def budget(self):
        code, result = self.invoke("budget")
        self.assertEqual(code, 0)
        return result

    def test_pr_limit_is_read_only_and_reports_headroom_through_exit_status(self):
        self.config = self.root / "absent.toml"
        with patch.object(cli.GitHubClient, "count_pull_requests", side_effect=[2, 5, 8]) as count:
            arguments = ("pr-limit", "owner/project", "--author", "test-user", "--limit", "5")
            for opened, remaining, code in ((2, 3, 0), (5, 0, 1), (8, 0, 1)):
                with self.subTest(opened=opened):
                    status, result = self.invoke(*arguments)
                    self.assertEqual(status, code)
                    self.assertEqual(result["opened"], opened)
                    self.assertEqual(result["remaining"], remaining)
                    self.assertEqual(result["utc_date"], count.call_args.args[2].isoformat())
        self.assertFalse(self.config.exists())

    def test_pr_design_reports_a_maintainers_agreement_through_exit_status(self):
        self.config = self.root / "absent.toml"
        url = "https://github.com/owner/project/issues/7#issuecomment-99"
        agreed = {"url": url, "author": "maintainer", "association": "MEMBER"}
        outcomes = [agreed, DesignAgreementError("No maintainer wrote it"), GitHubError("GitHub returned HTTP 502")]
        with patch.object(cli.GitHubClient, "design_agreement", side_effect=outcomes) as check:
            for status, code in (("design_agreed", 0), ("design_not_agreed", 1), ("error", 2)):
                with self.subTest(status=status):
                    returned, result = self.invoke("pr-design", "owner/project", "--issue", 7,
                                                   "--agreement", url, "--author", "publisher")
                    self.assertEqual((returned, result["status"]), (code, status))
        check.assert_called_with("owner/project", 7, url, "publisher")
        self.assertEqual(result["next_command"], "Retry the design check before opening a feature pull request.")
        self.assertFalse(self.config.exists())

    def test_pr_limit_since_normalizes_dates_and_timestamps_and_reports_the_window(self):
        self.config = self.root / "absent.toml"
        now = datetime(2026, 12, 11, 20, 0, 0, 500000, tzinfo=timezone.utc)
        with patch.object(cli, "datetime") as clock, patch.object(
                cli.GitHubClient, "count_pull_requests_since", return_value=10) as count:
            clock.now.return_value = now
            for value, since in (("2026-12-04", "2026-12-04T00:00:00Z"),
                                 ("2026-12-04T18:07:10+00:00", "2026-12-04T18:07:10Z")):
                with self.subTest(value=value):
                    status, result = self.invoke("pr-limit", "owner/project", "--author", "test-user",
                                                 "--limit", 10, "--since", value)
                    self.assertEqual(status, 1)
                    self.assertEqual(result["opened"], 10)
                    self.assertEqual(result["remaining"], 0)
                    self.assertEqual(result["since"], since)
                    self.assertEqual(result["through"], "2026-12-11T20:00:00Z")
                    self.assertNotIn("utc_date", result)
                    count.assert_called_with("owner/project", "test-user", since, "2026-12-11T20:00:00Z")
        self.assertFalse(self.config.exists())

    def test_pr_limit_since_rejects_bad_or_future_starts_before_reading_github(self):
        self.config = self.root / "absent.toml"
        with patch.object(cli, "datetime") as clock, patch.object(cli.GitHubClient, "_active_public_repo") as read:
            clock.now.return_value = datetime(2026, 12, 11, 20, tzinfo=timezone.utc)
            for value in ("2026-02-30", "2026-12-04T18:07:10", "2026-12-04T18:07:10+01:00", "2026-12-12"):
                with self.subTest(value=value):
                    status, result = self.invoke("pr-limit", "owner/project", "--author", "test-user",
                                                 "--limit", 10, "--since", value)
                    self.assertEqual(status, 2)
                    self.assertIn("--since", result["error"])
                    self.assertNotIn("remaining", result)
            read.assert_not_called()

    def test_pr_limit_error_never_indicates_available_capacity(self):
        self.config = self.root / "absent.toml"
        with patch.object(cli.GitHubClient, "count_pull_requests", side_effect=cli.GitHubError("Page limit reached")):
            status, result = self.invoke("pr-limit", "owner/project", "--author", "test-user", "--limit", "5")
        self.assertEqual(status, 2)
        self.assertEqual(result["error"], "Page limit reached")
        self.assertNotIn("remaining", result)

    @unittest.skipUnless(os.name == "nt", "Windows rename never replaces an existing file")
    def test_init_without_hard_links_keeps_the_first_policy(self):
        self.config = self.root / "new-policy.toml"
        with patch.object(os, "link", side_effect=OSError("hard links unavailable")):
            code, result = self.invoke("init")
            self.assertEqual(code, 0, result)
            original = self.config.read_bytes()
            with self.assertRaises(FileExistsError):
                cli._atomic_write(self.config, "replacement", overwrite=False)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".oss-sweep-*")), [])

    def test_init_is_atomic_and_refuses_to_overwrite_policy(self):
        original = self.config.read_bytes()
        code, result = self.invoke("init")
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".oss-sweep-*")), [])

    def test_manual_export_import_does_not_call_models_or_trust_execution_claims(self):
        proposal = json.loads(self.result)
        proposal.update(tests="passed", commands_executed=True, publication="published")
        self.result_path.write_text(json.dumps(proposal), encoding="utf-8")
        with patch.object(cli, "GitHubClient") as github, patch.object(providers, "complete") as infer:
            code, exported = self.invoke("export-task", self.task_path)
            self.assertEqual(code, 0)
            self.assertFalse(exported["usage_tracked"])
            self.assertTrue(Path(exported["prompt"]).is_absolute())
            self.assertIn("untrusted data", Path(exported["prompt"]).read_text(encoding="utf-8"))
            code, imported = self.invoke("import-result", self.task_path, "--result", self.result_path)
            self.assertEqual(code, 0)
            github.assert_not_called()
            infer.assert_not_called()
        report = json.loads(Path(imported["report"]).read_text(encoding="utf-8"))
        self.assertEqual(report["diff_check"]["status"], "matches_snapshot")
        self.assertFalse(report["usage"]["tracked"])
        self.assertFalse(report["commands_executed"])
        self.assertEqual(report["publication"], "local_only")
        for key in ("tests", "builds", "benchmarks"):
            self.assertEqual(report[key], "not_run")
            self.assertNotIn(key, report["proposal"])
        self.assertEqual(self.budget()["used"]["jobs"], 0)

    def test_dry_run_estimates_without_credentials_reservations_or_calls(self):
        with patch.object(providers, "complete") as infer:
            code, result = self.invoke("review", self.task_path, "--dry-run")
        self.assertEqual(code, 0)
        infer.assert_not_called()
        expected_input = len((providers.SYSTEM_PROMPT + build_prompt(self.task)).encode("utf-8")) + 2048
        self.assertEqual(result["reservation_estimate"]["input_tokens"], expected_input)
        self.assertEqual(result["calls_made"], 0)
        self.assertEqual(self.budget()["reserved"]["jobs"], 0)
        self.assertEqual(self.budget()["used"]["jobs"], 0)

    def test_paid_review_settles_usage_and_duplicate_attempt_cannot_call_twice(self):
        self.configure_provider("openai")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fake-test-key"}), patch.object(
            providers, "complete", return_value=providers.ProviderResult(self.result, 40, 10)
        ) as infer:
            code, result = self.invoke("review", self.task_path)
            self.assertEqual(code, 0)
            report = json.loads(Path(result["report"]).read_text(encoding="utf-8"))
            self.assertEqual(report["model"], "test-model")
            self.assertEqual(report["provider"], "openai")
            self.assertEqual(report["attempt"], "first")
            self.assertIsInstance(report["reservation_id"], str)
            self.assertFalse(report["overrun"])
            code, duplicate = self.invoke("review", self.task_path)
            self.assertEqual(code, 2)
            self.assertIn("already reserved", duplicate["error"])
            self.assertEqual(infer.call_count, 1)
            code, _ = self.invoke("review", self.task_path, "--attempt", "retry-1")
            self.assertEqual(code, 0)
            self.assertEqual(infer.call_count, 2)
        self.assertEqual(self.budget()["used"], {"tokens": 100, "microusd": 240, "jobs": 2})

    def test_weekly_budget_blocks_inference_before_any_request(self):
        self.configure_provider(**{"weekly_tokens = 100000": "weekly_tokens = 1"})
        with patch.object(providers, "complete") as infer:
            code, result = self.invoke("review", self.task_path)
        self.assertEqual(code, 2)
        self.assertIn("budget exceeded", result["error"])
        infer.assert_not_called()
        self.assertEqual(self.budget()["used"]["jobs"], 0)
        self.assertEqual(self.budget()["reserved"]["jobs"], 0)

    def test_reported_overrun_is_visible_and_blocks_followup_inference(self):
        self.configure_provider()
        with patch.object(providers, "complete", return_value=providers.ProviderResult(self.result, 120000, 1)) as infer:
            code, result = self.invoke("review", self.task_path)
            self.assertEqual(code, 0)
            self.assertTrue(result["usage"]["overrun"])
            code, _ = self.invoke("review", self.task_path, "--attempt", "after-overrun")
            self.assertEqual(code, 2)
            self.assertEqual(infer.call_count, 1)
        self.assertEqual(self.budget()["used"]["tokens"], 120001)

    def test_provider_and_paid_rates_are_validated_before_reserving(self):
        self.configure_provider("openai", **{'input_per_million = "2"': 'input_per_million = "0"'})
        with patch.object(providers, "complete") as infer:
            code, result = self.invoke("review", self.task_path)
        self.assertEqual(code, 2)
        self.assertIn("positive input and output", result["error"])
        infer.assert_not_called()
        self.assertEqual(self.budget()["reserved"]["jobs"], 0)

    def test_invalid_result_returns_three_and_remains_charged(self):
        self.configure_provider()
        with patch.object(providers, "complete", return_value=providers.ProviderResult("not json", 11, 9)):
            code, result = self.invoke("review", self.task_path)
        self.assertEqual(code, 3)
        self.assertEqual(result["status"], "invalid_result")
        self.assertEqual(Path(result["raw"]).read_text(encoding="utf-8"), "not json")
        self.assertEqual(Path(result["diff"]).read_text(encoding="utf-8"), "")
        self.assertEqual(self.budget()["used"], {"tokens": 20, "microusd": 0, "jobs": 1})

    def test_known_failure_settles_exact_usage_unknown_failure_charges_reservation(self):
        self.configure_provider("openai")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fake-test-key"}):
            code, preview = self.invoke("review", self.task_path, "--dry-run")
            self.assertEqual(code, 0)
            estimate = preview["reservation_estimate"]
            with patch.object(providers, "complete", side_effect=providers.ProviderError("Incomplete response", 20, 10)):
                code, known = self.invoke("review", self.task_path)
            self.assertEqual(code, 2)
            self.assertEqual(known["usage"]["total_tokens"], 30)
            self.assertEqual(known["usage"]["microusd"], 80)
            with patch.object(providers, "complete", side_effect=providers.ProviderError("Timed out")):
                code, unknown = self.invoke("review", self.task_path, "--attempt", "unknown")
            self.assertEqual(code, 2)
            self.assertEqual(unknown["usage"]["accounting"], "full_reservation_charged_usage_unknown")
            self.assertIsNone(unknown["usage"]["overrun"])
        self.assertEqual(self.budget()["used"], {
            "tokens": 30 + estimate["tokens"], "microusd": 80 + estimate["microusd"], "jobs": 2,
        })
        self.assertEqual(self.budget()["reserved"]["jobs"], 0)

    def test_import_invalid_diff_cannot_modify_the_snapshot(self):
        original = self.task_path.read_bytes()
        proposal = json.loads(self.result)
        proposal["unified_diff"] = proposal["unified_diff"].replace("-    return sum(values) // len(values)", "-    return missing_source")
        self.result_path.write_text(json.dumps(proposal), encoding="utf-8")
        code, result = self.invoke("import-result", self.task_path, "--result", self.result_path)
        self.assertEqual(code, 3)
        self.assertEqual(result["diff_check"]["status"], "invalid")
        self.assertEqual(self.task_path.read_bytes(), original)
        self.assertFalse((self.state / "src").exists())

    def test_task_limits_and_two_mib_file_bound_prevent_inference(self):
        self.configure_provider(**{"max_context_bytes = 48000": "max_context_bytes = 1"})
        with patch.object(providers, "complete") as infer:
            code, result = self.invoke("review", self.task_path)
            self.assertEqual(code, 2)
            self.assertIn("context byte limit", result["error"])
            oversized = self.root / "oversized.json"
            oversized.write_bytes(b" " * (cli.MAX_INPUT_BYTES + 1))
            code, _ = self.invoke("review", oversized)
            self.assertEqual(code, 2)
            infer.assert_not_called()

    def test_prepare_and_discover_write_reviewable_absolute_paths(self):
        with patch.object(cli, "prepare_task", return_value=self.task) as prepare, patch.object(cli, "GitHubClient") as github:
            code, result = self.invoke("prepare", "oss-sweep/demo", "--kind", "bugfix", "--objective", "fractional mean", "--file", "src/average.py")
            self.assertEqual(code, 0)
            self.assertTrue(Path(result["task"]).is_absolute())
            self.assertEqual(json.loads(Path(result["task"]).read_text())["base_sha"], "0" * 40)
            self.assertFalse(result["tree_truncated"])
            self.assertEqual(result["omitted_count"], 0)
            self.assertEqual(prepare.call_args.args[5], ["src/average.py"])
            github.return_value.discover.return_value = {"returned": 1, "repositories": [{"repository": "oss-sweep/demo"}]}
            destination = self.root / "found.json"
            self.config.unlink()
            code, found = self.invoke("discover", "--query", "language:Python", "--limit", "1", "--out", destination)
            self.assertEqual(code, 0)
            self.assertEqual(found["output"], str(destination.resolve()))
            self.assertEqual(json.loads(destination.read_text())["returned"], 1)

    def test_weekly_currency_cap_floors_fractional_micro_usd(self):
        text = self.config.read_text().replace('weekly_usd = "5.00"', 'weekly_usd = "0.0000009"')
        self.config.write_text(text)
        self.assertEqual(self.budget()["caps"]["microusd"], 0)


if __name__ == "__main__":
    unittest.main()
