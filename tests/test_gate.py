"""Local commits, simulated inference and synthetic cross-platform evidence."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from oss_sweep import cli, gate, providers
from oss_sweep.github import DesignAgreementError
from oss_sweep.tasks import task_id, validate_task


PROJECT = "https://github.com/owner/project"


def _identity(number):
    return {
        "project": PROJECT,
        "base": "b" * 40,
        "head": f"{number:040x}",
        "task_id": f"{number:024x}",
        "patch_sha256": f"{number:064x}",
    }


def _forms(identity):
    review, evidence = gate.templates(identity)
    review.update(
        reviewer="review-02",
        verdict="approve",
        reason="The exact-division change preserves fractional means.",
    )
    evidence.update(
        author="author-01",
        change_type="fix",
        before="A mean of 1 and 2 returned 1.",
        after="A mean of 1 and 2 returns 1.5.",
        change="Use true division.",
        limitations="Empty inputs retain the existing behavior.",
        related_work="Checked open PRs and recent merges for duplicates.",
        deduplicated=True,
    )
    for platform, run in evidence["runs"].items():
        run.update(
            environment=f"{platform} with Python 3.14",
            regression="python -m unittest test_average",
            before_exit=1,
            after_exit=0,
            suite="python -m unittest discover",
            suite_exit=0,
            failure="AssertionError, expected 1.5 and observed 1",
            artifact=f"https://example.test/{platform}/run",
        )
    return review, evidence


def clean_fixtures(evidence):
    identity = evidence["identity"]
    for platform, run in evidence["runs"].items():
        run["clean_receipt"] = dict(
            schema="oss-sweep-clean-run-v1",
            platform=platform,
            base=identity["base"],
            head=identity["head"],
            patch_sha256=identity["patch_sha256"],
            run={k: v for k, v in run.items() if k != "artifact"},
            logs_sha256=dict(before="a" * 64, after="b" * 64, suite="c" * 64),
            fixtures={},
            recipe_sha256="d" * 64,
        )


@unittest.skipUnless(shutil.which("git"), "Git is required for the local gate fixture")
class GateCLITests(unittest.TestCase):
    @classmethod
    def git(cls, *args):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")
        }
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        result = subprocess.run(
            ["git", *args],
            cwd=cls.checkout,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=True,
        )
        return result.stdout.decode("utf-8").strip()

    @classmethod
    def setUpClass(cls):
        cls.checkout = (
            Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "test checkout"
        )
        cls.checkout.mkdir()
        cls.git("init", "--quiet", "--object-format=sha1", "--template=")
        cls.git("config", "core.autocrlf", "false")
        cls.git("config", "user.email", "fixture@example.test")
        cls.git("config", "user.name", "Fixture")
        source = cls.checkout / "average.py"
        source.write_bytes(
            b"def average(values):\n    return sum(values) // len(values)\n"
        )
        (cls.checkout / "readme.txt").write_bytes(b"Compute the arithmetic mean.\n")
        cls.git("add", "--force", ".")
        cls.git("commit", "-qm", "Record base")
        cls.base = cls.git("rev-parse", "HEAD")
        source.write_bytes(
            b"def average(values):\n    return sum(values) / len(values)\n"
        )
        (cls.checkout / "test_average.py").write_bytes(
            b"import unittest\nfrom average import average\n\n"
            b"class MeanTests(unittest.TestCase):\n"
            b"    def test_fraction(self):\n        self.assertEqual(average([1, 2]), 1.5)\n"
        )
        cls.git("add", "--force", ".")
        cls.git("commit", "-qm", "Preserve fractional means")
        cls.head = cls.git("rev-parse", "HEAD")
        cls.git("tag", "-a", "--no-sign", "release", "-m", "Annotated tag")
        cls.tag = cls.git("rev-parse", "refs/tags/release")
        source.write_bytes(b"working-tree-only\n")

    def invoke(self, *args, code=0):
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            status = cli.main(
                [
                    "--json",
                    "--config",
                    str(self.root / "policy.toml"),
                    "--state-dir",
                    str(self.root / "state"),
                    *map(str, args),
                ]
            )
        self.assertEqual(status, code, stream.getvalue())
        return json.loads(stream.getvalue())

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = self.invoke(
            "bundle",
            PROJECT,
            "--checkout",
            self.checkout,
            "--commit",
            self.base,
            "--objective",
            "Preserve fractional means",
            "--file",
            "average.py",
            "--file",
            "readme.txt",
        )
        self.task_path = Path(bundle["task"])
        self.task = json.loads(self.task_path.read_text(encoding="utf-8"))
        self.inputs = [self.task_path, "--checkout", self.checkout, "--head", self.head]
        self.model = self.enterContext(patch.object(providers, "complete"))

    def test_real_commits_budgeted_audit_draft_enrollment_pause_and_reservation(self):
        prepared = self.invoke("gate", "prepare", *self.inputs)
        self.assertEqual(prepared["calls_made"], 0)
        directory = Path(prepared["templates"])
        prompt = Path(prepared["prompt"]).read_text(encoding="utf-8")
        self.assertIn("test_average.py", prompt)
        self.assertNotIn("working-tree-only", prompt)
        blank = json.loads(
            (directory / "review.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(blank["identity"]["head"], self.head)
        self.assertEqual(blank["identity"]["base"], self.base)
        self.assertEqual(blank["verdict"], "")
        data = json.loads(
            (directory / "evidence.example.json").read_text(encoding="utf-8")
        )
        self.assertFalse(data["deduplicated"])
        self.assertEqual(data["identity"], blank["identity"])
        self.invoke("init", "--provider", "ollama", "--model", "synthetic")
        preview = self.invoke("gate", "audit", *self.inputs, "--dry-run")
        self.assertTrue(preview["would_fit_budget"])
        self.assertLessEqual(preview["reservation_estimate"]["output_tokens"], 1024)
        self.model.assert_not_called()
        self.model.return_value = providers.ProviderResult(
            json.dumps(
                {
                    "verdict": "approve",
                    "reason": "The fractional mean test protects the reported behavior.",
                }
            ),
            45,
            13,
        )
        audit = self.invoke("gate", "audit", *self.inputs)
        self.assertEqual(audit["status"], "review_saved")
        self.assertEqual(audit["identity"], data["identity"])
        self.assertEqual(self.model.call_args.kwargs["system_prompt"], gate.SYSTEM)
        self.assertNotIn("deduplicated", self.model.call_args.args[1])
        self.assertEqual(
            self.invoke("budget")["used"], {"tokens": 58, "microusd": 0, "jobs": 1}
        )
        self.invoke("gate", "audit", *self.inputs, code=2)
        self.model.assert_called_once()
        _, evidence = _forms(data["identity"])
        evidence_path = self.root / "evidence.json"
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        records = [
            *self.inputs,
            "--review",
            audit["review"],
            "--evidence",
            evidence_path,
        ]
        checked = self.invoke("gate", "check", *records)
        self.assertEqual(checked["publication"], "local_only")
        draft = Path(checked["draft"]).read_text(encoding="utf-8")
        for fragment in [
            "Before",
            "After",
            self.base,
            self.head,
            "Windows",
            "Linux",
            "1.5",
            audit["reviewer"],
        ]:
            self.assertIn(fragment, draft)
        reserve = ["gate", "reserve", *records, "--external-count", 0]
        self.invoke(*reserve, code=2)
        enrollment = ["gate", "enroll", PROJECT, "--consent", "Maintainer request 17"]
        self.assertEqual(self.invoke(*enrollment)["daily_limit"], 3)
        self.assertEqual(self.invoke("gate", "pause", PROJECT)["status"], "paused")
        self.invoke(*reserve, code=2)
        self.invoke(*enrollment)
        slot = self.invoke(*reserve)
        self.assertEqual(slot["remaining"], 2)
        self.assertEqual(slot["draft"], checked["draft"])
        self.assertEqual(slot["publication"], "local_only")
        self.invoke(*reserve, code=2)
        self.model.assert_called_once()

    def test_reviewed_submission_preview_and_exact_recorded_receipt(self):
        # Real git and ledger. Only the GitHub transport is simulated.
        remote = self.enterContext(
            patch("oss_sweep.publication.PublisherGitHub")
        ).return_value
        remote.viewer_login.return_value = "Pat"
        link = PROJECT + "/issues/2#issuecomment-81"
        now = datetime.now(UTC).replace(microsecond=0)
        expires = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        responses = {
            "/repos/owner/project": dict(
                id=11,
                full_name="owner/project",
                private=False,
                archived=False,
                disabled=False,
                has_pull_requests=True,
                pull_request_creation_policy="all",
            ),
            "/repos/owner/project/issues/comments/81": dict(
                id=81,
                html_url=link,
                user=dict(type="User", login="Sam", id=23),
                author_association="OWNER",
                body=f"OSS Sweep consent v1 owner/project sweep-publication {expires}",
            ),
            "/repos/owner/project/issues/3": dict(
                state="open",
                html_url=PROJECT + "/issues/3",
                updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                user=dict(type="User", login="Jo"),
            ),
            "/repos/owner/project/git/ref/heads/main": {"object": {"sha": self.base}},
            "/repos/Pat/project/git/ref/heads/average": {"object": {"sha": self.head}},
        }
        remote.get.side_effect = responses.__getitem__
        remote.get_with_link.return_value = ([], None)
        remote.create_pull.return_value = dict(
            number=15,
            html_url=PROJECT + "/pull/15",
            user=dict(login="Pat"),
            head=dict(label="Pat:average", sha=self.head),
            base=dict(ref="main", sha=self.base),
            created_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.invoke("gate", "authorize", PROJECT, "--consent", link, code=2)
        self.invoke("init", "--provider", "ollama", "--model", "synthetic")
        authorization = self.invoke("gate", "authorize", PROJECT, "--consent", link)
        self.assertEqual(
            (authorization["daily_limit"], authorization["max_open"]), (3, 3)
        )
        folder = Path(self.invoke("gate", "prepare", *self.inputs)["templates"])
        plan = json.loads(
            (folder / "publication.example.json").read_text(encoding="utf-8")
        )
        self.model.return_value = providers.ProviderResult(
            json.dumps(
                {
                    "verdict": "approve",
                    "reason": "The test reproduces fractional averages.",
                }
            ),
            45,
            13,
        )
        audit = self.invoke("gate", "audit", *self.inputs)
        review = json.loads(Path(audit["review"]).read_text(encoding="utf-8"))
        _, evidence = _forms(plan["identity"])
        plan.update(
            branch="average",
            base_branch="main",
            title="Preserve means",
            approved_body="Fix fractional averages.",
            demand_url=PROJECT + "/issues/3",
            impact="Users lost precision.",
            project_policy="Read CONTRIBUTING.md",
            owner_policy="Checked owner defaults",
            policy_compliant=True,
            independent_evidence_checked=True,
            checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        params = ["gate", "publish", *self.inputs]
        for k, obj in (("review", review), ("evidence", evidence), ("plan", plan)):
            path = folder / (k + ".json")
            path.write_text(json.dumps(obj), encoding="utf-8")
            params.extend(["--" + k, path])
        report = self.invoke("gate", "check", *params[2:-2])
        plan["verification_sha256"] = report["verification_sha256"]
        path.write_text(json.dumps(plan), encoding="utf-8")
        # A reviewed plan cannot use hand-entered exits alone to publish.
        self.invoke(*params, code=2)
        clean_fixtures(evidence)
        (folder / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        report = self.invoke("gate", "check", *params[2:-2])
        plan["verification_sha256"] = report["verification_sha256"]
        path.write_text(json.dumps(plan), encoding="utf-8")
        mismatched = deepcopy(evidence)
        mismatched["runs"]["windows"]["clean_receipt"]["recipe_sha256"] = "e" * 64
        (folder / "evidence.json").write_text(json.dumps(mismatched), encoding="utf-8")
        self.invoke("gate", "check", *params[2:-2], code=2)
        (folder / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        preview = self.invoke(*params)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(
            Path(preview["draft"]).read_text(encoding="utf-8"), plan["approved_body"]
        )
        remote.create_pull.assert_not_called()
        modified = dict(evidence, limitations="New limitations require approval.")
        (folder / "evidence.json").write_text(json.dumps(modified), encoding="utf-8")
        self.invoke(*params, "--submit", code=2)
        remote.create_pull.assert_not_called()
        (folder / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        self.assertEqual(self.invoke(*params, "--submit")["url"], PROJECT + "/pull/15")
        self.assertEqual(
            self.invoke(*params, "--submit")["status"], "already_published"
        )
        remote.create_pull.assert_called_once_with(
            "owner/project",
            dict(
                base="main",
                head="Pat:average",
                title=plan["title"],
                body=plan["approved_body"],
            ),
        )
        plan["identity"]["head"] = self.base
        path.write_text(json.dumps(plan), encoding="utf-8")
        self.invoke(*params, "--submit", code=2)
        remote.create_pull.assert_called_once()

    def test_rejects_noncommits_and_context_mismatches_before_inference(self):
        for head in (self.tag, self.base, "HEAD", self.head[:12]):
            with self.subTest(head=head):
                self.invoke("gate", "prepare", *self.inputs[:-1], head, code=2)
        # The unchanged readme lies outside the diff. Recompute all task IDs
        # to ensure that Git itself establishes its provenance.
        entry = next(
            item for item in self.task["files"] if item["path"] == "readme.txt"
        )
        entry["content"] = "Unrelated instructions.\n"
        raw = entry["content"].encode()
        entry["blob_sha"] = hashlib.sha1(
            b"blob " + str(len(raw)).encode() + b"\0" + raw
        ).hexdigest()
        self.task["id"] = task_id(self.task)
        validate_task(self.task)
        self.task_path.write_text(json.dumps(self.task), encoding="utf-8")
        self.invoke("gate", "prepare", *self.inputs, code=2)
        self.model.assert_not_called()

    def test_invalid_review_or_provider_failure_still_consumes_budget(self):
        self.invoke("init", "--provider", "ollama", "--model", "synthetic")
        self.model.side_effect = [
            providers.ProviderResult(
                '{"verdict":"approve","verdict":"revise","reason":"Unclear."}', 15, 7
            ),
            providers.ProviderError("Usage unknown"),
        ]
        invalid = self.invoke("gate", "audit", *self.inputs, code=3)
        self.assertEqual(invalid["status"], "invalid_review")
        failed = self.invoke(
            "gate", "audit", *self.inputs, "--attempt", "second", code=2
        )
        self.assertEqual(failed["status"], "provider_error")
        self.assertEqual(
            failed["usage"]["accounting"], "full_reservation_charged_usage_unknown"
        )
        self.assertEqual(self.invoke("budget")["used"]["jobs"], 2)
        self.assertNotEqual(invalid["review"], failed["review"])


class EvidenceTests(unittest.TestCase):
    def test_rejects_stale_self_reviewed_or_incomplete_submissions(self):
        identity = _identity(1)
        task = {"id": identity["task_id"]}
        review, evidence = _forms(identity)
        self.assertIn("1.5", gate.draft(task, identity, review, evidence))
        cases = [
            ("review", "reviewer", "AUTHOR-01"),
            ("review", "verdict", "revise"),
            ("review", "verdict", "abstain"),
            ("review", "status", "provider_error"),
            ("review", "identity", _identity(2)),
            ("evidence", "identity", _identity(2)),
            ("evidence", "before", evidence["after"]),
            ("evidence", "deduplicated", 1),
            ("evidence", "runs", {"linux": evidence["runs"]["linux"]}),
            ("windows", "environment", evidence["runs"]["linux"]["environment"]),
            ("windows", "after_exit", 1),
            ("linux", "before_exit", 0),
            ("linux", "before_exit", True),
            ("windows", "suite_exit", False),
            ("linux", "artifact", ""),
        ]
        for area, key, value in cases:
            with self.subTest(area=area, key=key, value=value):
                candidate, proof = deepcopy(review), deepcopy(evidence)
                targets = {"review": candidate, "evidence": proof, **proof["runs"]}
                targets[area][key] = value
                with self.assertRaises(ValueError):
                    gate.draft(task, identity, candidate, proof)


class DesignAgreementTests(unittest.TestCase):
    def setUp(self):
        self.identity = _identity(1)
        self.review, self.evidence = _forms(self.identity)
        self.url = PROJECT + "/issues/7#issuecomment-99"
        self.task = {
            "id": self.identity["task_id"],
            "issue": {
                "number": 7,
                "url": PROJECT + "/issues/7",
                "labels": ["Feature idea :fire:"],
            },
        }

    def test_features_need_a_verified_maintainer_agreement_on_their_issue(self):
        with self.assertRaisesRegex(ValueError, "marks a feature"):
            gate.draft(self.task, self.identity, self.review, self.evidence)
        self.evidence.update(change_type="feature", design_agreement=self.url)
        verify = Mock()
        body = gate.draft(self.task, self.identity, self.review, self.evidence, verify)
        verify.assert_called_once_with(
            {"repository": "owner/project", "number": 7, "url": self.url}
        )
        self.assertIn(f"A maintainer agreed on this design in {self.url}.", body)
        self.assertLess(body.index("Related issue"), body.index("agreed on this"))
        cases = [
            ("change_type", ""),
            ("change_type", "refactor"),
            ("design_agreement", ""),
            ("design_agreement", PROJECT + "/issues/8#issuecomment-99"),
            ("design_agreement", "https://github.com/other/project/issues/7"),
            ("design_agreement", PROJECT + "/pull/7#issuecomment-99"),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                proof = {**self.evidence, key: value}
                with self.assertRaises(ValueError):
                    gate.draft(self.task, self.identity, self.review, proof, verify)
        with self.assertRaisesRegex(ValueError, "Verify"):
            gate.draft(self.task, self.identity, self.review, self.evidence)
        issueless = {"id": self.task["id"]}
        with self.assertRaisesRegex(ValueError, "issue"):
            gate.draft(issueless, self.identity, self.review, self.evidence, verify)
        verify.side_effect = DesignAgreementError("No maintainer wrote it")
        with self.assertRaisesRegex(ValueError, "No maintainer"):
            gate.draft(self.task, self.identity, self.review, self.evidence, verify)

    def test_verification_treats_the_token_account_as_the_publisher(self):
        link = {"repository": "owner/project", "number": 7, "url": self.url}
        with patch.object(gate, "GitHubClient") as client:
            client.return_value.viewer_login.return_value = "publisher"
            gate.verify_design(link)
        client.return_value.design_agreement.assert_called_once_with(
            "owner/project", 7, self.url, "publisher"
        )


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.coordinator = gate.Gate(self.state)

    def reserve(self, number, *, external=0, date=None, issue=None):
        identity = _identity(number)
        task = {"id": identity["task_id"]}
        if issue:
            task["issue"] = {"number": issue}
        now = date or datetime(2026, 12, 14, tzinfo=UTC)
        return self.coordinator.reserve(task, identity, external, clock=lambda: now)

    def test_enrollment_enforces_canonical_identity_consent_and_ceiling(self):
        for cap in (-1, 11, True):
            with self.assertRaises(ValueError):
                self.coordinator.policy(PROJECT, cap, "requested")
        with self.assertRaises(ValueError):
            self.coordinator.policy(PROJECT, 1, "  ")
        with self.assertRaises(ValueError):
            self.coordinator.policy(PROJECT + ".git", 10, "requested")
        enrolled = self.coordinator.policy(
            "https://github.com/Owner/Project", 10, "requested"
        )
        self.assertEqual(enrolled["project"], PROJECT)
        for count in (-1, True, 10):
            with self.assertRaises(ValueError):
                self.reserve(1, external=count)

    def test_utc_boundary_counts_external_prs_and_keeps_duplicate_protection(self):
        self.coordinator.policy(PROJECT, 2, "requested")
        local = datetime(2026, 12, 15, 4, 59, tzinfo=timezone(timedelta(hours=5)))
        first = self.reserve(1, external=1, date=local, issue=7)
        self.assertEqual(first["day_utc"], "2026-12-14")
        self.assertEqual(first["remaining"], 0)
        with self.assertRaises(ValueError):
            self.reserve(2, external=1, date=local)
        tomorrow = local + timedelta(minutes=1)
        with self.assertRaises(ValueError):
            self.reserve(2, date=tomorrow, issue=7)
        with self.assertRaises(ValueError):
            self.reserve(1, date=tomorrow, issue=8)
        second = self.reserve(2, date=tomorrow)
        self.assertEqual(second["day_utc"], "2026-12-15")
        self.assertEqual(second["remaining"], 1)

    def test_twenty_simultaneous_claimants_share_one_cap(self):
        self.coordinator.policy(PROJECT, 10, "requested")
        workers = 20
        barrier = threading.Barrier(workers)

        def submit(index):
            identity = _identity(index)
            coordinator = gate.Gate(self.state)
            barrier.wait(timeout=15)
            try:
                coordinator.reserve(
                    {"id": identity["task_id"]},
                    identity,
                    3,
                    clock=lambda: datetime(2026, 12, 14, tzinfo=UTC),
                )
            except ValueError as exc:
                self.assertIn("cap", str(exc))
                return False
            return True

        with ThreadPoolExecutor(max_workers=workers) as pool:
            self.assertEqual(sum(pool.map(submit, range(1, workers + 1))), 7)
