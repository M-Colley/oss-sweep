"""Synthetic, offline validation of recorded performance evidence."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from oss_sweep import gate, performance


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.identity = {
            "project": "https://github.com/owner/project",
            "base": "a" * 40,
            "head": "b" * 40,
            "patch_sha256": "c" * 64,
            "task_id": "d" * 24,
        }
        self.review, self.evidence = gate.templates(self.identity)
        self.review.update(
            reviewer="independent", verdict="approve", reason="No change in output."
        )
        digest = sha256(b"fixture").hexdigest()
        self.evidence.update(
            author="author",
            deduplicated=True,
            change_type="fix",
            before="Recomputed every row.",
            after="Reuses identical rows.",
            change="Cache repeated work.",
            related_work="Checked related work.",
            limitations="Applies to repeated rows only.",
            performance=dict(
                input_sha256=digest,
                metric="Elapsed time",
                unit="ms",
                workload="100 duplicate rows",
                direction="lower",
                min_gain_pct=10,
                max_regression_pct=5,
            ),
        )
        for platform, run in self.evidence["runs"].items():
            run.update(
                environment=f"{platform} with Python 3.14",
                regression="python compare.py",
                before_exit=0,
                after_exit=0,
                suite="python -m unittest",
                base_suite_exit=0,
                suite_exit=0,
                artifact=f"https://example.org/{platform}",
                benchmark=dict(
                    identity=deepcopy(self.identity),
                    input_sha256=digest,
                    command="python bench.py",
                    correctness="100 equal rows.",
                    outputs_match=True,
                    method="alternating" if platform == "linux" else "paired",
                    pairs=[[100, 90], [10, 10.5], [20, 15]],
                ),
            )
        self.win = self.evidence["runs"]["windows"]
        self.bench = self.win["benchmark"]
        self.plan = self.evidence["performance"]

    def draft(self, kind="performance"):
        return gate.draft({"kind": kind}, self.identity, self.review, self.evidence)

    def test_new_samples_invalidate_the_approved_plan_even_on_the_same_commit(self):
        before = gate.verification_digest(self.review, self.evidence)
        self.evidence["runs"]["linux"]["benchmark"]["pairs"] = [[100, 1]] * 3
        self.assertNotEqual(
            before, gate.verification_digest(self.review, self.evidence)
        )

    def test_paired_median_differs_from_ratio_of_medians(self):
        body = self.draft()
        self.assertIn("| Windows | 3 | 20 | 15 | 10% | -5% to 25% |", body)
        self.assertIn("100 equal rows.", body)
        self.assertIn(self.bench["input_sha256"], body)
        self.assertNotIn("failure evidence", body)
        with self.assertRaisesRegex(ValueError, "baseline failure"):
            self.draft("bugfix")

    def test_higher_is_better_and_fields_are_escaped(self):
        self.plan.update(
            direction="higher", metric="Rate | <flag> @user", unit="rows/s"
        )
        for run in self.evidence["runs"].values():
            run["benchmark"]["pairs"] = [[10, 15], [12, 15], [10, 12]]
        body = self.draft()
        self.assertIn("| Windows | 3 | 10 | 15 | 25% | 20% to 50% |", body)
        self.assertNotIn("Rate |", body)
        self.assertNotIn("@user", body)
        self.assertNotIn("<flag>", body)

    def test_limits_apply_on_each_platform_without_rounding_or_discarding_outliers(
        self,
    ):
        self.bench["pairs"][1][1] = 10.50000001
        with self.assertRaisesRegex(ValueError, "Windows worst pair"):
            self.draft()
        self.bench["pairs"] = [[10, 9.000001], [10, 10], [10, 5]]
        with self.assertRaisesRegex(ValueError, "Windows median"):
            self.draft()

    def test_invalid_claims(self):
        for obj, key, values in [
            (self.plan, "min_gain_pct", [0, -1, True, float("nan")]),
            (self.plan, "max_regression_pct", [None, False, -1, float("inf")]),
            (self.plan, "direction", ["faster", None]),
            (self.plan, "workload", ["", "a\nb"]),
            (self.plan, "unit", [" "]),
            (self.win, "artifact", [""]),
            (self.win, "environment", ["Linux with Python 3.14 "]),
            (self.bench, "method", ["unknown"]),
            (self.bench, "correctness", [""]),
            (self.bench, "outputs_match", [False, 1]),
            (self.bench, "input_sha256", ["b" * 64]),
            (
                self.bench,
                "pairs",
                [
                    [],
                    [[2, 1]] * 2,
                    [[1]] * 3,
                    [[0, 0]] * 3,
                    [[2, -1]] * 3,
                    [[True, 1]] * 3,
                    [[1, float("nan")]] * 3,
                ],
            ),
        ]:
            for value in values:
                with self.subTest(key=key, value=value):
                    previous = obj[key]
                    obj[key] = value
                    with self.assertRaises(ValueError):
                        self.draft()
                    obj[key] = previous
        for key in ("before_exit", "after_exit", "base_suite_exit", "suite_exit"):
            for value in (1, False, None):
                self.win[key] = value
                with self.assertRaisesRegex(ValueError, key):
                    self.draft()
                self.win[key] = 0

    def test_rebase_or_changed_patch_invalidates_nested_records(self):
        for key in self.identity:
            with self.subTest(field=key):
                self.bench["identity"][key] = "stale"
                with self.assertRaisesRegex(ValueError, "Stale Windows"):
                    self.draft()
                self.bench["identity"][key] = self.identity[key]
        self.evidence.pop("performance")
        with self.assertRaisesRegex(ValueError, "performance plan"):
            self.draft()

    def test_offline_command_rejects_changed_input_and_review(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture, review, evidence = (
            root / name for name in ("fixture", "review", "evidence")
        )
        fixture.write_bytes(b"fixture")
        evidence.write_text(json.dumps(self.evidence), encoding="utf-8")
        review.write_text(json.dumps(self.review), encoding="utf-8")
        args = [str(evidence), "--review", str(review), "--input", str(fixture)]
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(performance.main(args), 0)
        self.assertIn("Median paired gain", out.getvalue())
        self.assertIn(self.identity["patch_sha256"], out.getvalue())
        fixture.write_bytes(b"other")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as failure:
            performance.main(args)
        self.assertEqual(failure.exception.code, 2)
        fixture.write_bytes(b"fixture")
        self.review["identity"]["head"] = "e" * 40
        review.write_text(json.dumps(self.review), encoding="utf-8")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            performance.main(args)
