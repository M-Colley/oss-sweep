"""Verify the coordinator's permission inventory against isolated GitHub data."""

from contextlib import closing
from datetime import timedelta
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep.gate import Gate
from oss_sweep.github import GitHubError
from oss_sweep.permissions import permissions
from oss_sweep.publication import Authority
from test_publication import CONSENT, NOW, PROJECT, Remote, proposal


class IssueRemote(Remote):
    issues_enabled = True

    def get(self, path, params=None):
        if path.endswith("/issues/comments/82"):
            item = super().get("/repos/acme/demo/issues/comments/81")
            return dict(
                item,
                id=82,
                html_url=PROJECT + "/issues/1#issuecomment-82",
                body="OSS Sweep consent v1 acme/demo sweep-issues 2027-01-31T23:59:59Z",
            )
        item = super().get(path, params)
        if path == "/repos/acme/demo":
            item["has_issues"] = self.issues_enabled
        return item


class PermissionTests(unittest.TestCase):
    def test_issue_only_replaces_broader_grant_and_plain_text_shows_status(self):
        from oss_sweep.presentation import render

        self.remote.consent = self.remote.consent.replace(
            "sweep-publication", "sweep-auto-fixes"
        )
        self.authority.authorize(PROJECT, CONSENT, scope="sweep-auto-fixes")
        self.authority.authorize(
            PROJECT, PROJECT + "/issues/1#issuecomment-82", scope="sweep-issues"
        )
        self.remote.issues_enabled = False
        report = permissions(self.authority, verify=True)
        self.assertIn("changed", render(report))
        self.assertEqual([r["scope"] for r in report["grants"]], ["sweep-issues"])
        with self.assertRaisesRegex(ValueError, "paused or missing"):
            self.authority.publish(proposal(), issue=2)

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.path = Path(state.name)
        self.policy = self.path / "policy.json"
        self.policy.write_text('{"exclude":[]}', encoding="utf-8")
        self.enterContext(
            patch.dict(os.environ, OSS_SWEEP_POLICY_FILE=str(self.policy))
        )
        self.gate = Gate(self.path)
        self.remote = IssueRemote()
        self.now = NOW
        self.authority = Authority(self.gate, self.remote, clock=lambda: self.now)

    def test_inventory_preserves_pauses_and_offline_enrollments_without_logging_in(
        self,
    ):
        self.gate.policy(PROJECT, 0, "paused")
        other = "https://gitlab.com/example/sample"
        self.gate.policy(other, 2, "operator note")
        with patch.object(self.remote, "viewer_login", side_effect=AssertionError):
            report = permissions(self.authority, verify=True)
        grants = {r["project"]: r for r in report["grants"]}
        self.assertEqual(grants[PROJECT]["status"], "paused")
        self.assertEqual(grants[other]["status"], "offline_only")
        self.assertEqual(grants[other]["daily_limit"], 2)
        self.assertNotIn("operator note", str(report))

    def test_inventory_separates_exclusions_by_source_and_honors_owner_stops(self):
        self.authority.authorize(PROJECT, CONSENT, limit=2, max_open=3)
        self.authority.config = {
            "issues": {"exclude": ["acme/DEMO#29"]},
            "repositories": {"exclude": ["test/other"]},
        }
        self.policy.write_text('{"exclude":["ACME/*"]}', encoding="utf-8")
        with patch.object(self.remote, "viewer_login", side_effect=AssertionError):
            report = permissions(self.authority, verify=True)
        self.assertEqual(
            report["exclusions"],
            {
                "OSS_SWEEP_POLICY_FILE": ["acme/*"],
                "repositories.exclude": ["test/other"],
                "issues.exclude": ["acme/demo#29"],
            },
        )
        self.assertEqual(report["grants"][0]["status"], "excluded")
        self.policy.unlink()
        with self.assertRaises(OSError):
            permissions(self.authority)

    def test_recorded_grant_has_limits_but_requires_live_recheck(self):
        self.authority.authorize(PROJECT, CONSENT, limit=1, max_open=2)
        with patch.object(self.remote, "viewer_login", side_effect=AssertionError):
            entry = permissions(self.authority)["grants"][0]
            self.assertEqual(entry["status"], "recorded")
            self.assertEqual(entry["scope"], "sweep-publication")
            self.assertEqual(entry["daily_limit"], 1)
            self.assertEqual(entry["max_open"], 2)
            self.assertEqual(entry["url"], CONSENT)
            self.now += timedelta(days=1000)
            report = permissions(self.authority, verify=True)
            self.assertEqual(report["grants"][0]["status"], "expired")

    def test_live_checks_distinguish_retraction_from_network_failure(self):
        self.authority.authorize(PROJECT, CONSENT)

        def status():
            return permissions(self.authority, verify=True)["grants"][0]["status"]

        self.assertEqual(status(), "verified")
        with patch.object(self.remote, "viewer_login", return_value="Lee"):
            self.assertEqual(status(), "changed")
        with patch.object(self.remote, "get", side_effect=GitHubError("offline")):
            self.assertEqual(status(), "unverified")
        self.remote.consent = "Stop"
        self.assertEqual(status(), "changed")
        self.assertEqual(permissions(self.authority)["grants"][0]["status"], "recorded")

    def test_issue_grant_and_pr_grant_are_separate_and_live(self):
        self.authority.authorize(PROJECT, CONSENT)
        self.authority.authorize(
            PROJECT, PROJECT + "/issues/1#issuecomment-82", scope="sweep-issues"
        )

        def scopes():
            report = permissions(self.authority, verify=True)
            return {r["scope"]: r["status"] for r in report["grants"]}

        self.assertEqual(
            scopes(), {"sweep-issues": "verified", "sweep-publication": "verified"}
        )
        self.remote.issues_enabled = False
        self.assertEqual(
            scopes(), {"sweep-issues": "changed", "sweep-publication": "verified"}
        )
        self.gate.policy(PROJECT, 0, "paused")
        self.assertEqual(scopes(), {None: "paused"})
        self.remote.issues_enabled = True
        for link, scope in (
            (CONSENT, "sweep-publication"),
            (PROJECT + "/issues/1#issuecomment-82", "sweep-issues"),
        ):
            with self.assertRaisesRegex(ValueError, "Revoked"):
                self.authority.authorize(PROJECT, link, scope=scope)

    def test_sweep_issues_alone_cannot_unlock_publication(self):
        authorization = self.authority.authorize(
            PROJECT, PROJECT + "/issues/1#issuecomment-82", scope="sweep-issues"
        )
        self.assertEqual(authorization["daily_issue_limit"], 1)
        self.assertNotIn("daily_limit", authorization)
        with self.assertRaisesRegex(ValueError, "paused or missing"):
            self.authority.publish(proposal(), issue=2)

    def test_automatic_fix_grant_requires_live_issue_access(self):
        self.remote.consent = self.remote.consent.replace(
            "sweep-publication", "sweep-auto-fixes"
        )
        self.remote.issues_enabled = False
        with self.assertRaisesRegex(ValueError, "issues"):
            self.authority.authorize(PROJECT, CONSENT, scope="sweep-auto-fixes")
        self.remote.issues_enabled = True
        self.authority.authorize(PROJECT, CONSENT, scope="sweep-auto-fixes")
        entry = permissions(self.authority, verify=True)["grants"][0]
        self.assertEqual(entry["scope"], "sweep-auto-fixes")
        self.assertEqual(entry["status"], "verified")
        self.assertEqual(entry["daily_issue_limit"], 1)
        self.assertEqual(entry["daily_limit"], 3)
        self.assertEqual(entry["max_open"], 3)
        self.remote.issues_enabled = False
        self.assertEqual(
            permissions(self.authority, verify=True)["grants"][0]["status"], "changed"
        )

    def test_same_comment_cannot_be_edited_to_expand_permission(self):
        self.authority.authorize(PROJECT, CONSENT)
        for scope in ("sweep-issues", "sweep-auto-fixes"):
            self.remote.consent = (
                f"OSS Sweep consent v1 acme/demo {scope} 2027-01-31T23:59:59Z"
            )
            with self.assertRaisesRegex(ValueError, "fresh consent"):
                self.authority.authorize(PROJECT, CONSENT, scope=scope)
        self.assertEqual(
            permissions(self.authority)["grants"][0]["scope"], "sweep-publication"
        )

    def test_legacy_policy_keeps_limits_and_cannot_file_issues_after_migration(self):
        self.authority.authorize(PROJECT, CONSENT, limit=1, max_open=2)
        with closing(sqlite3.connect(self.gate.path)) as db, db:
            db.execute("ALTER TABLE authorizations DROP COLUMN scope")
            db.execute("DROP TABLE issue_grants")
        restarted = Authority(Gate(self.path), self.remote, clock=lambda: self.now)
        grant = permissions(restarted, verify=True)["grants"][0]
        self.assertEqual(grant["scope"], "sweep-publication")
        self.assertEqual(grant["status"], "verified")
        self.assertEqual((grant["daily_limit"], grant["max_open"]), (1, 2))
        self.assertNotIn("daily_issue_limit", grant)
