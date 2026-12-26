"""Exercise the operator CLI on disposable Git objects without external requests."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import clean_run, gate


@unittest.skipUnless(shutil.which("git"), "Needs Git")
class CleanRunTests(unittest.TestCase):
    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return (
            subprocess.check_output(["git", *args], cwd=self.repo, env=env, timeout=20)
            .decode()
            .strip()
        )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "source with space"
        self.repo.mkdir()
        self.git("init", "--quiet", "--template=", "--object-format=sha1")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.name", "Sample")
        self.git("config", "user.email", "sample@example.test")
        src = self.repo / "calc.py"
        src.write_text("answer=1\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        self.base = self.git("rev-parse", "HEAD")
        src.write_text("answer=2\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            """
import os
from pathlib import Path
import unittest
import calc

class Check(unittest.TestCase):
    def test_answer(self):
        self.assertFalse(any(k in os.environ for k in ('GITHUB_TOKEN', 'OPENAI_API_KEY', 'PYTHONPATH', 'MODEL', 'CHAT_CONTEXT')))
        self.assertFalse(Path('.git').exists())
        self.assertFalse(Path('dirty').exists())
        Path('dirty').touch(exist_ok=False)
        self.assertEqual(Path.home().resolve(), (Path.cwd().parent / 'home').resolve())
        (Path.home() / 'marker').touch(exist_ok=False)
        self.assertEqual(calc.answer, 2)
""",
            encoding="utf-8",
        )
        self.git("add", ".")
        self.git("commit", "-qm", "Head")
        self.head = self.git("rev-parse", "HEAD")
        src.write_text("raise AssertionError('dirty tree')", encoding="utf-8")
        (self.repo / "dirty").touch()
        self.output = self.root / "run.json"
        self.recipe = dict(
            regression=["python", "-m", "unittest", "test_calc"],
            suite=["python", "-m", "unittest", "discover"],
            failure="AssertionError: 1 != 2",
            before_exit=1,
            fixtures=["test_calc.py"],
        )

    def invoke(self, *, trusted=True):
        recipe = self.root / "recipe.json"
        recipe.write_text(json.dumps(self.recipe), encoding="utf-8")
        args = [
            "--checkout",
            str(self.repo),
            "--base",
            self.base,
            "--head",
            self.head,
            "--recipe",
            str(recipe),
            "--output",
            str(self.output),
        ]
        if trusted:
            args.append("--trusted")
        capture = io.StringIO()
        with (
            redirect_stderr(capture),
            redirect_stdout(capture),
            patch.dict(
                os.environ,
                GITHUB_TOKEN="redacted",
                OPENAI_API_KEY="redacted",
                MODEL="example",
                CHAT_CONTEXT="private",
                PYTHONPATH=str(self.repo),
            ),
        ):
            result = clean_run.main(args)
        return result, capture.getvalue()

    def test_cli_separates_three_processes_and_preserves_checked_out_sources(self):
        code, text = self.invoke()
        self.assertEqual(code, 0, text)
        receipt = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(receipt["run"]["regression"], "python -m unittest test_calc")
        self.assertEqual(receipt["run"]["before_exit"], 1)
        self.assertEqual(receipt["run"]["after_exit"], 0)
        self.assertEqual(receipt["run"]["suite_exit"], 0)
        self.assertEqual(
            receipt["fixtures"]["test_calc.py"],
            sha256((self.repo / "test_calc.py").read_bytes()).hexdigest(),
        )
        self.assertIn("dirty tree", (self.repo / "calc.py").read_text())
        self.assertNotIn("redacted", text)
        for stage, digest in receipt["logs_sha256"].items():
            data = Path(f"{self.output}.{stage}.log").read_bytes()
            self.assertEqual(sha256(data).hexdigest(), digest)
        self.assertIn(
            b"AssertionError: 1 != 2", Path(f"{self.output}.before.log").read_bytes()
        )
        identity = {
            "base": self.base,
            "head": self.head,
            "patch_sha256": sha256(
                gate.read_patch(
                    self.repo, {"base_sha": self.base, "files": []}, self.head
                ).encode()
            ).hexdigest(),
        }
        clean_run.validate_receipt(
            receipt, identity, receipt["platform"], receipt["run"]
        )
        for field in (
            "base",
            "head",
            "patch_sha256",
            "platform",
            "schema",
            "recipe_sha256",
            "logs_sha256",
            "fixtures",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                clean_run.validate_receipt(
                    {**receipt, field: "invalid"},
                    identity,
                    receipt["platform"],
                    receipt["run"],
                )
        for field in receipt["run"]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                clean_run.validate_receipt(
                    receipt,
                    identity,
                    receipt["platform"],
                    {**receipt["run"], field: False},
                )
        self.assertEqual(self.invoke()[0], 2)

    def test_require_trusted_operator_and_explicit_test_inputs(self):
        self.assertEqual(self.invoke(trusted=False)[0], 2)
        for change in (
            dict(regression="python -m unittest"),
            dict(regression=["sh", "run.sh"]),
            dict(regression=["python", "-c", "pass"]),
            dict(timeout=0),
            dict(before_exit=True),
            dict(fixtures=["../other"]),
            dict(fixtures=["calc.py"]),
            dict(fixtures=["test_missing.py"]),
        ):
            with self.subTest(change=change), patch.dict(self.recipe, change):
                self.assertEqual(self.invoke()[0], 2)
        self.assertEqual(list(self.root.glob("run.json*")), [])

    def test_require_specific_failure_even_if_import_failure_has_expected_exit(self):
        self.recipe["fixtures"] = []
        code, message = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("diagnostic", message)
        self.assertFalse(self.output.exists())

    def test_a_skipped_head_regression_does_not_demonstrate_a_fix(self):
        test = self.repo / "test_calc.py"
        test.write_text(
            test.read_text(encoding="utf-8").replace(
                "    def test_answer",
                "    @unittest.skipIf(calc.answer == 2, 'missing result')\n    def test_answer",
            ),
            encoding="utf-8",
        )
        self.git("add", "test_calc.py")
        self.git("commit", "-qm", "Skip on head")
        self.head = self.git("rev-parse", "HEAD")
        code, message = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("skipped", message)
        self.assertFalse(self.output.exists())

    def test_a_passing_head_suite_is_required(self):
        self.recipe["suite"] = ["python", "-m", "unittest", "nonexistent_test_module"]
        code, message = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("suite exit", message)
        self.assertFalse(self.output.exists())

    def test_the_test_budget_stops_runaway_commands(self):
        (self.repo / "test_slow.py").write_text(
            "import time\ntime.sleep(30)\n", encoding="utf-8"
        )
        self.git("add", "test_slow.py")
        self.git("commit", "-qm", "Slow test")
        self.head = self.git("rev-parse", "HEAD")
        self.recipe.update(
            timeout=1, regression=["python", "test_slow.py"], fixtures=["test_slow.py"]
        )
        code, message = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("time or output", message)
        self.assertFalse(self.output.exists())

    def test_performance_runs_both_full_suites_and_correctness_checks(self):
        self.base = self.head
        (self.repo / "note.txt").write_text("Equivalent behavior.", encoding="utf-8")
        self.git("add", "note.txt")
        self.git("commit", "-qm", "Head with identical results")
        self.head = self.git("rev-parse", "HEAD")
        self.recipe.update(mode="performance", fixtures=[], before_exit=0, failure="")
        code, message = self.invoke()
        self.assertEqual(code, 0, message)
        receipt = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(receipt["run"]["base_suite_exit"], 0)
        self.assertEqual(
            set(receipt["logs_sha256"]), {"before", "after", "suite", "base_suite"}
        )
        with self.assertRaises(ValueError):
            clean_run.validate_receipt(
                receipt, receipt, receipt["platform"], receipt["run"]
            )
        public = dict(receipt["run"])
        del public["failure"]
        clean_run.validate_receipt(
            receipt, receipt, receipt["platform"], public, performance=True
        )
