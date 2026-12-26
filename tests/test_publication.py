"""Exercise the coordinator with a simulated public GitHub repository."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import tempfile
import threading
import unittest
from unittest.mock import patch

from oss_sweep.gate import Gate
from oss_sweep.github import GitHubError
from oss_sweep.publication import Authority
from oss_sweep.gate import save_audit, verification_digest
from test_gate import _forms, clean_fixtures

PROJECT = "https://github.com/acme/demo"
CONSENT = PROJECT + "/issues/1#issuecomment-81"
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)


def proposal(i=1):
    identity = dict(
        project=PROJECT,
        task_id=f"{i:024x}",
        base="a" * 40,
        head=f"{i:040x}",
        patch_sha256=f"{i:064x}",
    )
    return dict(
        identity=identity,
        branch=f"fix-{i}",
        base_branch="main",
        title="Restore missing rows",
        demand_url=PROJECT + f"/issues/{i + 1}",
        impact="Reports omitted the last row.",
        project_policy="Follow CONTRIBUTING.md",
        owner_policy="Checked org defaults",
        policy_compliant=True,
        independent_evidence_checked=True,
        approved_body="Restores the last row.",
        checked_at="2026-12-24T11:58:00Z",
    )


def audited(state, plan):
    identity = plan["identity"]
    payload = json.dumps({"identity": identity, "task": {"kind": "fix"}})
    nonce = Gate(state).begin_audit(identity, payload)
    review = save_audit(
        state,
        identity,
        '{"verdict":"approve","reason":"Verified the pinned change."}',
        {"reservation_id": nonce},
        payload=payload,
        nonce=nonce,
    )
    review.pop("review")
    _, evidence = _forms(identity)
    clean_fixtures(evidence)
    plan["verification_sha256"] = verification_digest(review, evidence)
    return payload, review, {"kind": "fix"}, evidence


class Remote:
    def __init__(self):
        self.items = []
        self.sends = 0
        self.fail = False
        self.consent = (
            "OSS Sweep consent v1 acme/demo sweep-publication 2027-01-31T23:59:59Z"
        )

    def viewer_login(self):
        return "Pat"

    def get(self, path, params=None):
        if path == "/repos/acme/demo":
            return dict(
                id=555,
                full_name="Acme/Demo",
                private=False,
                disabled=False,
                archived=False,
                has_pull_requests=True,
                pull_request_creation_policy="all",
            )
        if path == "/repos/acme/demo/issues/comments/81":
            return dict(
                id=81,
                body=self.consent,
                html_url=CONSENT,
                author_association="MEMBER",
                user=dict(login="Dev", type="User", id=4),
            )
        if path.startswith("/repos/acme/demo/issues/"):
            return dict(
                html_url=PROJECT + "/issues/" + path.split("/")[-1],
                state="open",
                updated_at="2026-12-24T11:50:00Z",
                user=dict(login="Ann", type="User"),
            )
        if path == "/repos/acme/demo/git/ref/heads/main":
            return {"object": {"sha": "a" * 40}}
        if path.startswith("/repos/Pat/demo/git/ref/heads/fix-"):
            return {"object": {"sha": f"{int(path.split('-')[-1]):040x}"}}
        raise AssertionError(path)

    def get_with_link(self, path, params):
        assert path == "/repos/acme/demo/pulls"
        rows = [r for r in self.items if params["state"] in ("all", r["state"])]
        if "head" in params:
            rows = [r for r in rows if r["head"]["label"] == params["head"]]
        return rows, None

    def add(self, n, state="closed"):
        item = dict(
            number=n,
            html_url=PROJECT + f"/pull/{n}",
            state=state,
            created_at="2026-12-24T12:00:00Z",
            user={"login": "pat"},
            head={"sha": f"{n:040x}", "label": f"Pat:fix-{n}"},
            base={"ref": "main", "sha": "a" * 40},
            draft=True,
        )
        self.items.insert(0, item)
        return item

    def create_pull(self, repo, data):
        self.sends += 1
        item = self.add(int(data["head"].split("-")[-1]), "open")
        if self.fail:
            raise GitHubError("timeout")
        return item


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.remote = Remote()
        self.now = NOW
        self.authority = Authority(
            Gate(self.state), self.remote, clock=lambda: self.now
        )
        self.authority.authorize(PROJECT, CONSENT, limit=10, max_open=1)

    def publish(self, i=1, submit=True):
        plan = proposal(i)
        return self.authority.publish(
            plan,
            issue=i + 1,
            submit=submit,
            audit=audited(self.state, plan),
            change_type="fix",
        )

    def test_reviewed_issue_cannot_be_substituted_by_a_caller(self):
        plan = proposal()
        payload, review, task, evidence = audited(self.state, plan)
        with self.assertRaisesRegex(ValueError, "issue"):
            self.authority.publish(
                plan,
                submit=True,
                change_type="fix",
                audit=(payload, review, dict(task, issue={"number": 99}), evidence),
            )
        self.assertEqual(self.remote.sends, 0)

    def test_no_submission_without_a_clean_audit(self):
        with self.assertRaisesRegex(ValueError, "audit"):
            self.authority.publish(proposal(), issue=2, submit=True)
        self.assertEqual(self.remote.sends, 0)

    def test_default_three_open_and_three_per_day(self):
        self.authority.authorize(PROJECT, CONSENT)
        for i in range(1, 4):
            self.assertEqual(self.publish(i)["status"], "published")
        with self.assertRaisesRegex(ValueError, "Open pull"):
            self.publish(4)
        self.remote.items[0]["state"] = "closed"
        with self.assertRaisesRegex(ValueError, "Daily"):
            self.publish(4)
        self.assertEqual(self.remote.sends, 3)

    def test_one_slot_left_across_twenty_coordinator_calls(self):
        for i in range(101, 110):
            self.remote.add(i)
        barrier = threading.Barrier(20)

        def run(i):
            barrier.wait(timeout=20)
            try:
                return self.publish(i)["status"]
            except ValueError:
                return "held"

        with ThreadPoolExecutor(20) as pool:
            result = list(pool.map(run, range(1, 21)))
        self.assertEqual(result.count("published"), 1)
        self.assertEqual(self.remote.sends, 1)

    def test_preview_then_submit_and_idempotent_replay(self):
        for i in range(101, 110):
            self.remote.add(i)
        self.assertEqual(self.publish(submit=False)["remaining"], 1)
        self.assertEqual(self.remote.sends, 0)
        self.assertEqual(self.publish()["status"], "published")
        self.assertEqual(self.publish()["status"], "already_published")
        self.remote.items[0]["state"] = "closed"
        with self.assertRaisesRegex(ValueError, "Daily"):
            self.publish(2)
        self.assertEqual(self.remote.sends, 1)

    def test_pending_intent_survives_timeout_and_restart(self):
        self.remote.fail = True
        with self.assertRaises(GitHubError):
            self.publish()
        self.authority = Authority(
            Gate(self.state), self.remote, clock=lambda: self.now
        )
        with self.assertRaisesRegex(ValueError, "reconcile"):
            self.publish(2)
        self.assertEqual(self.authority.reconcile(PROJECT)["url"], PROJECT + "/pull/1")
        self.assertEqual(self.publish()["status"], "already_published")
        self.assertEqual(self.remote.sends, 1)

    def test_cannot_silently_clear_a_missing_receipt(self):
        with patch.object(
            self.remote, "create_pull", side_effect=GitHubError("offline")
        ):
            with self.assertRaises(GitHubError):
                self.publish()
        head = proposal()["identity"]["head"]
        self.assertEqual(
            self.authority.reconcile(PROJECT, confirm_absent=head)["status"],
            "uncertain",
        )
        self.now += timedelta(minutes=11)
        self.assertEqual(self.authority.reconcile(PROJECT)["status"], "uncertain")
        self.assertEqual(
            self.authority.reconcile(PROJECT, confirm_absent=head)["status"],
            "cleared_by_operator",
        )
        self.assertEqual(self.publish()["status"], "published")

    def test_local_pause_revokes_evidence_and_unverified_ledger_is_insufficient(self):
        gate = Gate(self.state)
        gate.policy(PROJECT, 0, "paused")
        with self.assertRaisesRegex(ValueError, "Revoked"):
            self.authority.authorize(PROJECT, CONSENT)
        gate.policy(PROJECT, 1, "legacy permission")
        with self.assertRaisesRegex(ValueError, "paused"):
            self.publish()
        self.assertEqual(self.remote.sends, 0)

    def test_expired_wrong_scope_or_retracted_consent_blocks_publication(self):
        old = self.remote.consent
        for consent in (
            old.replace("publication", "volunteers"),
            old.replace("2027", "2020"),
            "",
            old.replace("acme", "other"),
            old + "!",
        ):
            self.remote.consent = consent
            with self.assertRaises((ValueError, GitHubError)):
                self.publish()
        self.assertEqual(self.remote.sends, 0)

    def test_live_exclusions_are_rechecked_and_invalid_policy_is_not_ignored(self):
        path = self.state / "policy.json"
        with patch.dict("os.environ", OSS_SWEEP_POLICY_FILE=str(path)):
            with self.assertRaises(OSError):
                self.publish()
            for data in ("{}", '{"exclude":["ACME/*"]}', '{"exclude":["Acme/Demo"]}'):
                path.write_text(data, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.publish()
            path.write_text('{"exclude":[]}', encoding="utf-8")
            self.assertEqual(self.publish(submit=False)["status"], "preview")
        self.assertEqual(self.remote.sends, 0)

    def test_changes_to_remote_head_or_publisher_and_missing_evidence_block(self):
        for key, value in (
            ("policy_compliant", False),
            ("independent_evidence_checked", False),
            ("branch", "fix-8"),
            ("demand_url", PROJECT + "/issues/8"),
            ("checked_at", "2025-01-01T00:00:00Z"),
        ):
            plan = proposal()
            plan[key] = value
            with self.assertRaises(ValueError):
                self.authority.publish(plan, issue=2, submit=True)
        with patch.object(self.remote, "viewer_login", return_value="Lee"):
            with self.assertRaises(ValueError):
                self.publish()
        self.assertEqual(self.remote.sends, 0)

    def test_shifted_day_or_missing_api_data_does_not_consume_a_slot(self):
        with patch.object(
            self.remote, "get_with_link", side_effect=GitHubError("failed")
        ):
            with self.assertRaises(GitHubError):
                self.publish()
        original = self.remote.get_with_link

        def advance(*a, **kw):
            result = original(*a, **kw)
            if kw.get("state", a[-1].get("state")) == "all":
                self.now += timedelta(days=1)
            return result

        with patch.object(self.remote, "get_with_link", side_effect=advance):
            with self.assertRaisesRegex(ValueError, "UTC day"):
                self.publish()
        self.assertEqual(self.remote.sends, 0)
        self.assertEqual(self.authority.reconcile(PROJECT)["status"], "clear")

    def test_pagination_includes_drafts_closed_and_prior_days_open_work(self):
        self.remote.add(6, "open")["created_at"] = "2026-01-01T09:00:00Z"
        with self.assertRaisesRegex(ValueError, "Open pull request"):
            self.publish()
        self.remote.items.clear()
        for i in range(6, 16):
            self.remote.add(i)

        def pages(path, params):
            if params["state"] == "open":
                return [], None
            if params["page"] == 1:
                return self.remote.items[
                    :5
                ], '<https://api.github.com/ignored>; rel="next"'
            return self.remote.items[5:], None

        with patch.object(self.remote, "get_with_link", side_effect=pages):
            with self.assertRaisesRegex(ValueError, "Daily"):
                self.publish()
        self.assertEqual(self.remote.sends, 0)

    def test_self_report_needs_explicit_invitation_not_any_maintainer_comment(self):
        plan = proposal()
        plan["demand_url"] += "#issuecomment-82"
        original = self.remote.get

        def respond(path):
            if path.endswith("/comments/82"):
                return dict(
                    id=82,
                    html_url=plan["demand_url"],
                    author_association="MEMBER",
                    user=dict(type="User", login="Dev", id=4),
                    body=reply,
                )
            item = original(path)
            if path.endswith("/issues/2"):
                item["user"]["login"] = "Pat"
            return item

        with patch.object(self.remote, "get", side_effect=respond):
            for reply in (
                "Please stop sending PRs.",
                "OSS Sweep request v1 acme/demo#3",
            ):
                with self.assertRaisesRegex(ValueError, "invitation"):
                    self.authority.publish(plan, issue=2, submit=True)
            reply = "OSS Sweep request v1 Acme/Demo#2"
            self.assertEqual(
                self.authority.publish(plan, issue=2, submit=False)["status"], "preview"
            )
        self.assertEqual(self.remote.sends, 0)

    def test_changed_base_on_receipt_holds_even_after_restart(self):
        send = self.remote.create_pull

        def moved(repo, data):
            item = send(repo, data)
            item["base"]["sha"] = "f" * 40
            return item

        with patch.object(self.remote, "create_pull", side_effect=moved):
            with self.assertRaisesRegex(GitHubError, "Receipt"):
                self.publish()
        restarted = Authority(Gate(self.state), self.remote, clock=lambda: self.now)
        with self.assertRaisesRegex(GitHubError, "Receipt"):
            restarted.reconcile(PROJECT)
        with self.assertRaisesRegex(ValueError, "reconcile"):
            self.publish(2)
        self.assertEqual(self.remote.sends, 1)

    def test_stale_approval_does_not_cover_a_new_issue_message(self):
        original = self.remote.get

        def change(path):
            result = original(path)
            if path.endswith("/issues/2"):
                result["updated_at"] = "2026-12-24T11:59:59Z"
            return result

        with patch.object(self.remote, "get", side_effect=change):
            with self.assertRaisesRegex(ValueError, "discussion"):
                self.publish()
        self.assertEqual(self.remote.sends, 0)
