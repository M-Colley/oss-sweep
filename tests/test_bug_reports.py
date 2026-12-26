"""Exercise attributed issue reporting and PR eligibility through the coordinator."""

from pathlib import Path
import tempfile
import unittest

from oss_sweep.bug_reports import IssueAuthority
from oss_sweep.gate import Gate
from oss_sweep.github import GitHubError
from unittest.mock import patch
from test_publication import Remote, CONSENT, NOW, PROJECT, proposal, audited


def report():
    return dict(
        project=PROJECT,
        title="Last line missing when exporting CSV",
        revision="a" * 40,
        impact="A customer record disappears on export.",
        steps=["Open the attached fixture.", "Export both rows."],
        expected="The CSV contains two rows.",
        actual="Only one row remains.",
        reporter="finder",
        reviewer="verifier",
        project_policy="Checked CONTRIBUTING and template",
        owner_policy="Checked the owner's defaults",
        independent_reproduction=True,
        safe_to_publish=True,
        deduplicated=True,
        policy_compliant=True,
        operator_approved=True,
        checked_at="2026-12-24T11:58:00Z",
    )


class Issues(Remote):
    def __init__(self):
        super().__init__()
        self.consent = self.consent.replace("sweep-publication", "sweep-auto-fixes")
        self.issues = []
        self.pr_body = None

    def get(self, path, params=None):
        if path == "/repos/acme/demo":
            return dict(super().get(path), has_issues=True)
        if path == "/repos/acme/demo/issues/2" and self.issues:
            return self.issues[0]
        if path == "/search/issues":
            return dict(total_count=0, incomplete_results=False, items=[])
        return super().get(path, params)

    def get_with_link(self, path, params):
        if path == "/repos/acme/demo/issues":
            return self.issues, None
        return super().get_with_link(path, params)

    def create_issue(self, repo, data):
        item = dict(
            data,
            number=2,
            html_url=PROJECT + "/issues/2",
            state="open",
            comments=0,
            created_at="2026-12-24T12:00:00Z",
            updated_at="2026-12-24T12:00:00Z",
            user=dict(login="Pat", type="User"),
        )
        self.issues.append(item)
        return item

    def create_pull(self, repo, data):
        self.pr_body = data["body"]
        return super().create_pull(repo, data)


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.remote = Issues()
        self.gate = Gate(Path(tmp.name))
        self.auth = IssueAuthority(self.gate, self.remote, clock=lambda: NOW)
        self.auth.authorize(PROJECT, CONSENT, scope="sweep-auto-fixes")

    def test_preview_filing_and_idempotent_reply(self):
        preview = self.auth.file_report(report())
        self.assertEqual(preview["status"], "preview")
        self.assertIn("An AI agent found this bug.", preview["body"])
        self.assertNotIn("verifier", preview["body"])
        self.assertEqual(self.remote.issues, [])
        result = self.auth.file_report(report(), submit=True)
        self.assertEqual(result["url"], PROJECT + "/issues/2")
        self.assertEqual(self.remote.issues[0]["body"], preview["body"])
        self.assertEqual(
            self.auth.file_report(report(), submit=True)["status"], "already_filed"
        )
        self.assertEqual(len(self.remote.issues), 1)

    def test_follow_up_only_for_unchanged_issue_and_preauthorized_fix(self):
        self.auth.file_report(report(), submit=True)
        plan = dict(proposal(), checked_at="2026-12-24T12:00:00Z")
        for field, bad in (
            ("body", "Changed"),
            ("title", "New title"),
            ("comments", 1),
            ("state", "closed"),
            ("updated_at", "2026-12-24T11:59:59Z"),
            ("user", {"login": "Ann", "type": "User"}),
        ):
            issue = self.remote.issues[0]
            old = issue[field]
            issue[field] = bad
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.auth.publish(plan, issue=2, submit=True, change_type="fix")
            issue[field] = old
        with self.assertRaises(ValueError):
            self.auth.publish(plan, issue=2, submit=True, change_type="feature")
        self.assertEqual(self.remote.sends, 0)
        preview = self.auth.publish(plan, issue=2, change_type="fix")
        self.assertIn("An AI agent found this bug.", preview["body"])
        self.assertIn(PROJECT + "/issues/2", preview["body"])
        self.auth.publish(
            plan,
            issue=2,
            submit=True,
            change_type="fix",
            audit=audited(self.gate.path.parent, plan),
        )
        self.assertEqual(self.remote.pr_body, preview["body"])

    def test_interrupted_request_recovers_once_with_exact_receipt(self):
        create = self.remote.create_issue

        def delayed(*args):
            create(*args)
            raise GitHubError("timeout")

        with (
            patch.object(self.remote, "create_issue", side_effect=delayed),
            self.assertRaises(GitHubError),
        ):
            self.auth.file_report(report(), submit=True)
        again = IssueAuthority(self.gate, self.remote, clock=lambda: NOW)
        with self.assertRaisesRegex(ValueError, "reconcile-issue"):
            again.file_report(report(), submit=True)
        with self.assertRaisesRegex(ValueError, "reconcile-issue"):
            again.publish(proposal(), issue=2, submit=True, change_type="fix")
        self.assertEqual(again.reconcile_issue(PROJECT)["url"], PROJECT + "/issues/2")
        self.assertEqual(again.reconcile_issue(PROJECT)["status"], "clear")
        self.assertEqual(len(self.remote.issues), 1)

    def test_issue_only_grant_and_later_auto_opt_in_require_specific_invitation(self):
        project = Gate(self.gate.path.parent / "issue-only")
        authority = IssueAuthority(project, self.remote, clock=lambda: NOW)
        auto = self.remote.consent
        self.remote.consent = auto.replace("sweep-auto-fixes", "sweep-issues")
        authority.authorize(PROJECT, CONSENT, scope="sweep-issues")
        authority.file_report(report(), submit=True)
        plan = dict(proposal(), checked_at="2026-12-24T12:00:00Z")
        with self.assertRaisesRegex(ValueError, "authorization"):
            authority.publish(plan, issue=2, submit=True, change_type="fix")
        original = self.remote.get

        def renewed(path, params=None):
            if path.endswith("/comments/82"):
                return dict(
                    original("/repos/acme/demo/issues/comments/81"),
                    id=82,
                    html_url=CONSENT[:-1] + "2",
                    body=auto,
                )
            return original(path, params)

        with patch.object(self.remote, "get", side_effect=renewed):
            authority.authorize(PROJECT, CONSENT[:-1] + "2", scope="sweep-auto-fixes")
            with self.assertRaisesRegex(ValueError, "invitation"):
                authority.publish(plan, issue=2, submit=True, change_type="fix")
        self.assertEqual(self.remote.sends, 0)

    def test_missing_review_and_newer_policy_take_precedence(self):
        for field in (
            "policy_compliant",
            "deduplicated",
            "safe_to_publish",
            "operator_approved",
            "independent_reproduction",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.auth.file_report(dict(report(), **{field: False}), submit=True)
        with self.assertRaises(ValueError):
            self.auth.file_report(dict(report(), reviewer="FINDER"), submit=True)
        self.remote.consent = "Please stop."
        with self.assertRaises(ValueError):
            self.auth.file_report(report(), submit=True)
        self.auth.config = {"repositories": {"exclude": ["Acme/*"]}}
        with self.assertRaisesRegex(ValueError, "excluded"):
            self.auth.file_report(report(), submit=True)
        self.assertEqual(self.remote.issues, [])

    def test_incomplete_or_duplicate_search_does_not_post(self):
        original = self.remote.get

        def blocked(path, params=None):
            if path == "/search/issues":
                return result
            return original(path, params)

        with patch.object(self.remote, "get", side_effect=blocked):
            for result in (
                dict(total_count=1, incomplete_results=False, items=[{}]),
                dict(total_count=0, incomplete_results=True, items=[]),
            ):
                with self.assertRaises((ValueError, GitHubError)):
                    self.auth.file_report(report(), submit=True)
        self.assertEqual(self.remote.issues, [])

    def test_daily_report_limit_includes_closed_and_local_receipts(self):
        self.auth.file_report(report(), submit=True)
        self.remote.issues[0]["state"] = "closed"
        for attempt in range(2):
            with (
                self.subTest(attempt=attempt),
                self.assertRaisesRegex(ValueError, "Daily issue"),
            ):
                self.auth.file_report(
                    dict(report(), title="Another failure"), submit=True
                )
            self.remote.issues.clear()
        self.assertEqual(self.remote.issues, [])
