from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oss_sweep.alerts import AlertStore, GitHubPullRequests, monitor_pull_requests
from oss_sweep.github import GitHubError


HEAD = "a" * 40


def timeline(*items, before=None):
    return {
        "nodes": list(items),
        "pageInfo": {"hasPreviousPage": before is not None, "startCursor": before},
    }


def comment(identity, *, owner=True, own=False, bot=False, days_ago=0, review=False):
    moment = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    return {
        "__typename": "PullRequestReview" if review else "IssueComment",
        "id": identity,
        "submittedAt" if review else "createdAt": moment,
        "viewerDidAuthor": own,
        "isMinimized": False,
        "author": {"__typename": "Bot" if bot else "User"},
        "authorAssociation": "OWNER" if owner else "CONTRIBUTOR",
        **({"state": "COMMENTED"} if review else {}),
    }


def pr(
    number=1,
    *,
    draft=False,
    checks="SUCCESS",
    mergeable="MERGEABLE",
    review="REVIEW_REQUIRED",
    discussion=None,
    head=HEAD,
):
    return {
        "id": f"pr-{number}",
        "number": number,
        "isDraft": draft,
        "mergeable": mergeable,
        "reviewDecision": review,
        "repository": {"nameWithOwner": "owner/repo"},
        "headRefOid": head,
        "commits": {
            "nodes": [{"commit": {"oid": head, "statusCheckRollup": {"state": checks}}}]
        },
        "timelineItems": discussion or timeline(),
    }


def page(*pulls, next_page=None, account="example"):
    return {
        "login": account,
        "pullRequests": {
            "nodes": list(pulls),
            "pageInfo": {"hasNextPage": next_page is not None, "endCursor": next_page},
        },
    }


class FakeGitHub:
    def __init__(self, pages, discussions=None):
        self.pages = pages
        self.discussions = discussions or {}
        self.inventory_reads = []
        self.discussion_reads = []

    def account(self):
        return next(
            (
                value["login"]
                for value in self.pages.values()
                if isinstance(value, dict)
            ),
            "example",
        )

    def inventory(self, after, since):
        self.inventory_reads.append(after)
        result = self.pages[after]
        if isinstance(result, Exception):
            raise result
        return result

    def discussion(self, node_id, before, since):
        self.discussion_reads.append((node_id, before))
        result = self.discussions[(node_id, before)]
        if isinstance(result, Exception):
            raise result
        return result


class AlertStoreTests(unittest.TestCase):
    def test_worker_alert_can_clear_and_recur(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            store = AlertStore(path)
            first = store.record("worker:outage", "Start the local service.")
            self.assertIsNotNone(first)
            self.assertIsNone(
                AlertStore(path).record("worker:outage", "Start the local service.")
            )
            store.resolve("worker:outage")
            self.assertEqual(store.list(active_only=True), [])
            self.assertIsNotNone(store.list()[0]["resolved_at"])
            again = store.record("worker:outage", "Start the local service.")
            self.assertNotEqual(first["id"], again["id"])

    @patch("oss_sweep.alerts._notify_desktop", return_value=False)
    def test_desktop_error_does_not_lose_the_worker_alert(self, notify):
        with TemporaryDirectory() as folder:
            store = AlertStore(Path(folder), desktop=True)
            alert = store.record("worker:outage", "Start the local service.")
            self.assertFalse(alert["desktop_delivered"])
            self.assertIsNone(store.record("worker:outage", "Start the local service."))
            self.assertEqual(len(store.list(active_only=True)), 1)
            notify.assert_called_once_with("Start the local service.")


class PullRequestMonitorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)

    def scan(self, *pulls, **options):
        return monitor_pull_requests(
            self.state, client=FakeGitHub({None: page(*pulls)}), **options
        )

    def active_kinds(self):
        return {
            alert["key"].rsplit(":", 1)[1]
            for alert in AlertStore(self.state).list(active_only=True)
        }

    def test_store_connections_scale_with_pages_instead_of_pulls(self):
        connect = AlertStore._connect
        pulls = [
            pr(i, checks="FAILURE" if i % 5 == 0 else "PENDING") for i in range(1, 51)
        ]
        with patch.object(
            AlertStore, "_connect", autospec=True, side_effect=connect
        ) as opened:
            self.scan(pr())
            one_page = opened.call_count
            opened.reset_mock()
            result = self.scan(*pulls)
            self.assertEqual(result["checked"], 50)
            self.assertEqual(len(result["alerts"]), 10)
            self.assertEqual(opened.call_count, one_page)
            opened.reset_mock()
            client = FakeGitHub(
                {None: page(*pulls, next_page="next"), "next": page(pr(51))}
            )
            result = monitor_pull_requests(self.state, client=client)
            self.assertEqual(result["alerts"], [])
            self.assertLessEqual(opened.call_count, one_page + 1)

    def test_checkpoint_failure_rolls_back_alerts_and_allows_retry(self):
        store = AlertStore(self.state)
        client = FakeGitHub({None: page(pr(checks="FAILURE"), next_page="next")})
        with closing(sqlite3.connect(store.path)) as connection:
            connection.execute("""
                CREATE TRIGGER reject_checkpoint BEFORE INSERT ON monitor_progress
                BEGIN SELECT RAISE(ABORT, 'checkpoint failed'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "checkpoint failed"):
                monitor_pull_requests(self.state, client=client, max_pages=1)
            self.assertEqual(store.list(), [])
            connection.execute("DROP TRIGGER reject_checkpoint")
        result = monitor_pull_requests(self.state, client=client, max_pages=1)
        self.assertEqual(client.inventory_reads, [None, None])
        self.assertEqual(len(result["alerts"]), 1)

    def test_discussion_reads_leave_the_worker_database_writable(self):
        store = AlertStore(self.state)
        client = FakeGitHub(
            {
                None: page(
                    pr(checks="FAILURE"),
                    pr(
                        2, discussion=timeline(comment("bot", bot=True), before="older")
                    ),
                )
            }
        )

        def read(*args):
            with closing(sqlite3.connect(store.path, timeout=0)) as connection:
                connection.execute("BEGIN IMMEDIATE")
            store.record("worker:outage", "Check worker.")
            return timeline(comment("maintainer"))

        with patch.object(client, "discussion", side_effect=read):
            result = monitor_pull_requests(self.state, client=client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.active_kinds(), {"ci", "discussion", "outage"})

    @patch("oss_sweep.alerts._notify_desktop", return_value=True)
    def test_actionable_events_deduplicate_in_a_single_desktop_popup(self, notify):
        pull = pr(
            checks="FAILURE",
            mergeable="CONFLICTING",
            review="CHANGES_REQUESTED",
            discussion=timeline(comment("maintainer")),
        )
        first = self.scan(
            pull, pr(2, checks="PENDING", mergeable="UNKNOWN"), desktop=True
        )
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["checked"], 2)
        self.assertEqual(len(first["alerts"]), 4)
        self.assertEqual(
            self.active_kinds(), {"changes", "conflict", "ci", "discussion"}
        )
        self.assertTrue(
            all(
                alert["url"].startswith("https://github.com/owner/repo/pull/1")
                for alert in first["alerts"]
            )
        )
        self.assertIn("Checks failed", notify.call_args.args[0])
        self.assertEqual(self.scan(pull, desktop=True)["alerts"], [])
        notify.assert_called_once()

    @patch("oss_sweep.alerts._notify_desktop", return_value=True)
    def test_desktop_inbox_written_before_notification(self, notify):
        path = self.state / "triage.html"
        with self.assertRaises(ValueError):
            self.scan(pr(), inbox=path.with_suffix(".exe"))
        self.scan(pr(checks="FAILURE"), desktop=True, inbox=path)
        self.assertTrue(path.is_file())
        self.assertIn("/checks", path.read_text(encoding="utf8"))
        self.assertEqual(notify.call_args.args[1], path.resolve())

    def test_ci_pending_retains_same_head_failure_and_other_head_clears_it(self):
        self.assertEqual(len(self.scan(pr(checks="ERROR"))["alerts"]), 1)
        self.assertEqual(self.scan(pr(checks="PENDING"))["alerts"], [])
        self.assertEqual(self.scan(pr(checks="ERROR"))["alerts"], [])
        self.assertEqual(self.active_kinds(), {"ci"})
        self.assertEqual(self.scan(pr(checks="PENDING", head="b" * 40))["alerts"], [])
        self.assertEqual(self.active_kinds(), set())
        self.assertEqual(
            len(self.scan(pr(checks="FAILURE", head="b" * 40))["alerts"]), 1
        )
        self.scan(pr(head="b" * 40))
        self.assertEqual(self.active_kinds(), set())

    def test_unanswered_maintainer_discussion_and_reply_resolution(self):
        self.assertEqual(
            self.scan(
                pr(
                    discussion=timeline(
                        comment("stale", days_ago=15),
                        comment("contributor", owner=False),
                        comment("bot", bot=True),
                    )
                )
            )["alerts"],
            [],
        )
        event = comment("maintainer", review=True)
        self.assertEqual(len(self.scan(pr(discussion=timeline(event)))["alerts"]), 1)
        self.assertEqual(
            self.scan(pr(discussion=timeline(event, comment("reply", own=True))))[
                "alerts"
            ],
            [],
        )
        self.assertEqual(self.active_kinds(), set())
        self.assertEqual(self.scan(pr(discussion=timeline(event)))["alerts"], [])
        self.assertEqual(
            len(
                self.scan(pr(discussion=timeline(event, comment("followup"))))["alerts"]
            ),
            1,
        )

    def test_draft_never_opens_alerts_and_closed_prs_clear_active_conditions(self):
        self.assertEqual(
            self.scan(pr(draft=True, checks="FAILURE", review="CHANGES_REQUESTED"))[
                "alerts"
            ],
            [],
        )
        self.assertEqual(len(self.scan(pr(checks="FAILURE"))["alerts"]), 1)
        self.assertEqual(self.scan()["checked"], 0)
        self.assertEqual(self.active_kinds(), set())

    def test_drafts_are_checked_with_explicit_opt_in(self):
        result = self.scan(
            pr(
                draft=True,
                checks="FAILURE",
                mergeable="CONFLICTING",
                review="CHANGES_REQUESTED",
                discussion=timeline(comment("maintainer")),
            ),
            include_drafts=True,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.active_kinds(), {"changes", "conflict", "ci", "discussion"})

    def test_draft_alerts_survive_a_default_scan_without_renotifying(self):
        draft = pr(
            draft=True, checks="FAILURE",
            discussion=timeline(comment("maintainer")),
        )
        self.assertEqual(len(self.scan(draft, include_drafts=True)["alerts"]), 2)
        self.scan(draft)
        self.assertEqual(self.active_kinds(), {"ci", "discussion"})
        self.assertEqual(self.scan(draft, include_drafts=True)["alerts"], [])
        self.scan(pr(draft=True), include_drafts=True)
        self.assertEqual(self.active_kinds(), set())

    def test_default_clears_previous_ready_conditions_when_a_pr_turns_draft(self):
        self.scan(pr(checks="FAILURE"))
        self.scan(pr(draft=True, checks="FAILURE"))
        self.assertEqual(self.active_kinds(), set())

    def test_switching_draft_mode_restarts_inventory_and_keeps_alerts(self):
        self.scan(pr(checks="FAILURE"))
        original = FakeGitHub({None: page(pr(2), next_page="old-tail")})
        read = monitor_pull_requests(self.state, client=original, max_pages=1)
        self.assertFalse(read["complete"])

        inclusive = FakeGitHub({
            None: page(pr(checks="FAILURE"), next_page="new-tail"),
            "new-tail": page(pr(2), pr(3)),
        })
        read = monitor_pull_requests(
            self.state, client=inclusive, max_pages=1, include_drafts=True
        )
        self.assertEqual(read["cycle_checked"], 1)
        finished = monitor_pull_requests(
            self.state, client=inclusive, max_pages=1, include_drafts=True
        )
        self.assertTrue(finished["complete"])
        self.assertEqual(finished["cycle_checked"], 3)
        self.assertEqual(inclusive.inventory_reads, [None, "new-tail"])
        default = FakeGitHub({None: page(pr(checks="FAILURE"), pr(2), pr(3))})
        self.assertTrue(monitor_pull_requests(self.state, client=default)["complete"])
        self.assertEqual(default.inventory_reads, [None])
        self.assertEqual(self.active_kinds(), {"ci"})

    def test_monitor_migrates_previous_alerts_and_resume_cursor(self):
        with closing(sqlite3.connect(self.state / "alerts.sqlite3")) as old:
            old.executescript("""
                CREATE TABLE alert (
                    id INTEGER PRIMARY KEY, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    message TEXT NOT NULL, url TEXT, created_at TEXT NOT NULL, resolved_at TEXT
                );
                CREATE TABLE monitor_progress (
                    account TEXT PRIMARY KEY, cursor TEXT NOT NULL, cursors TEXT NOT NULL,
                    pending TEXT NOT NULL, checked INTEGER NOT NULL
                );
                INSERT INTO monitor_progress
                VALUES ('github:example:', 'old-tail', '["old-tail"]', '{}', 1);
            """)
            old.execute(
                "INSERT INTO alert VALUES (1, ?, ?, ?, NULL, ?, NULL)",
                ("github:example:owner/repo#1:ci", HEAD, "Prior failure", "2026-01-01T00:00:00Z"),
            )
            old.commit()

        default = FakeGitHub({"old-tail": page(pr(2))})
        result = monitor_pull_requests(self.state, client=default)
        self.assertEqual(default.inventory_reads, ["old-tail"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["cycle_checked"], 2)
        self.assertEqual(self.active_kinds(), {"ci"})
        self.scan(pr(draft=True, checks="FAILURE"))
        self.assertEqual(self.active_kinds(), set())

    def test_pull_requests_and_discussions_follow_cursors(self):
        client = FakeGitHub(
            {
                None: page(
                    pr(discussion=timeline(comment("bot", bot=True), before="older")),
                    next_page="next",
                ),
                "next": page(pr(2, mergeable="CONFLICTING")),
            },
            {("pr-1", "older"): timeline(comment("maintainer"))},
        )
        output = monitor_pull_requests(self.state, client=client)
        self.assertEqual(output["status"], "ok")
        self.assertEqual(output["checked"], 2)
        self.assertEqual(client.inventory_reads, [None, "next"])
        self.assertEqual(client.discussion_reads, [("pr-1", "older")])
        self.assertEqual(self.active_kinds(), {"discussion", "conflict"})

    @patch("oss_sweep.alerts._notify_desktop")
    def test_incomplete_or_failed_inventory_keeps_unseen_alerts_without_popup(
        self, notify
    ):
        for next_page in (
            GitHubError("Request failed."),
            page(pr(3), next_page="next"),
        ):
            with self.subTest(next_page=next_page), TemporaryDirectory() as folder:
                state = Path(folder)
                monitor_pull_requests(
                    state, client=FakeGitHub({None: page(pr(checks="FAILURE"))})
                )
                pages = {None: page(pr(2), next_page="next"), "next": next_page}
                result = monitor_pull_requests(
                    state, client=FakeGitHub(pages), desktop=True
                )
                self.assertEqual(result["status"], "partial")
                self.assertFalse(result["complete"])
                self.assertEqual(result["checked"], 1)
                self.assertEqual(result["alerts"], [])
                self.assertEqual(len(AlertStore(state).list(active_only=True)), 1)
        notify.assert_not_called()

    def test_limited_passes_resume_and_prune_only_on_cycle_completion(self):
        self.scan(pr(checks="FAILURE"))
        first = monitor_pull_requests(
            self.state,
            client=FakeGitHub({None: page(pr(2), next_page="next")}),
            max_pages=1,
        )
        self.assertEqual(first["status"], "ok")
        self.assertFalse(first["complete"])
        self.assertEqual(first["cycle_checked"], 1)
        self.assertEqual(self.active_kinds(), {"ci"})

        second = monitor_pull_requests(
            self.state,
            client=FakeGitHub({"next": page(pr(3, mergeable="CONFLICTING"))}),
            max_pages=1,
        )
        self.assertEqual(second["status"], "ok")
        self.assertTrue(second["complete"])
        self.assertEqual(second["checked"], 1)
        self.assertEqual(second["cycle_checked"], 2)
        self.assertEqual(self.active_kinds(), {"conflict"})

    def test_current_head_mismatch_keeps_prior_failure_without_new_alert(self):
        self.scan(pr(checks="FAILURE"))
        pull = pr(head="b" * 40)
        pull["commits"]["nodes"][0]["commit"]["oid"] = HEAD
        result = self.scan(pull)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["alerts"], [])
        self.assertIn("current pull request head", result["errors"][0])
        self.assertEqual(self.active_kinds(), {"ci"})

    def test_account_switch_does_not_resolve_another_accounts_alerts(self):
        self.scan(pr(mergeable="CONFLICTING"))
        client = FakeGitHub({None: page(account="other")})
        self.assertEqual(
            monitor_pull_requests(self.state, client=client)["status"], "ok"
        )
        self.assertEqual(self.active_kinds(), {"conflict"})

    @patch("oss_sweep.alerts._notify_desktop", return_value=True)
    def test_monitor_alerts_once_after_two_read_failures_and_clears_after_recovery(
        self, notify
    ):
        unavailable = FakeGitHub({None: GitHubError("Cannot read GitHub.")})
        first = monitor_pull_requests(self.state, client=unavailable, desktop=True)
        second = monitor_pull_requests(self.state, client=unavailable, desktop=True)
        third = monitor_pull_requests(self.state, client=unavailable, desktop=True)
        self.assertEqual(first["alerts"], [])
        self.assertEqual(second["alerts"][0]["key"], "monitor:github.com:unavailable")
        self.assertEqual(third["alerts"], [])
        notify.assert_called_once()
        self.assertEqual(self.scan()["status"], "ok")
        self.assertEqual(self.active_kinds(), set())
        self.assertEqual(
            monitor_pull_requests(self.state, client=unavailable)["alerts"], []
        )

    @patch("oss_sweep.alerts.GitHubPullRequests")
    def test_large_inventory_run_has_a_bounded_longer_window(self, make_client):
        make_client.return_value = FakeGitHub({None: page()})
        result = monitor_pull_requests(self.state, max_pages=100)
        self.assertTrue(result["complete"])
        make_client.assert_called_once_with(max_seconds=1200)
        with self.assertRaisesRegex(ValueError, "1 to 200"):
            monitor_pull_requests(self.state, max_pages=201)


class GitHubPullRequestsTests(unittest.TestCase):
    @patch("oss_sweep.alerts.subprocess.run")
    def test_use_bounded_read_query_with_no_shell_or_interactive_prompt(self, run):
        payload = {"data": {"viewer": page()}}
        run.return_value = subprocess.CompletedProcess(
            [], 0, json.dumps(payload).encode()
        )
        GitHubPullRequests().inventory("cursor", "2026-01-01T00:00:00Z")
        command = run.call_args.args[0]
        self.assertEqual(
            command[:5], ["gh", "api", "--hostname", "github.com", "graphql"]
        )
        self.assertIn("after=cursor", command)
        self.assertTrue(any(argument.startswith("query=") for argument in command))
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertLessEqual(run.call_args.kwargs["timeout"], 25)

    @patch("oss_sweep.alerts.subprocess.run")
    def test_query_errors_use_safe_local_messages(self, run):
        run.return_value = subprocess.CompletedProcess(
            [], 1, b"secret upstream message"
        )
        with self.assertRaisesRegex(
            GitHubError, "could not read pull requests"
        ) as error:
            GitHubPullRequests().inventory(None, "2026-01-01T00:00:00Z")
        self.assertNotIn("secret", str(error.exception))

    @patch("oss_sweep.alerts.subprocess.run")
    def test_partial_inventory_checks_other_pages_without_resolving_unseen_alerts(self, run):
        def response(payload, returncode=0):
            return subprocess.CompletedProcess([], returncode, json.dumps(payload).encode())

        account = response({"data": {"viewer": {"login": "example"}}})
        first_page = {
            "data": {
                "viewer": page(pr(1, mergeable="CONFLICTING"), None, next_page="next"),
            },
            "errors": [
                {"type": "INTERNAL", "path": ["viewer", "pullRequests", "nodes", 1]},
            ],
        }
        run.side_effect = [
            account,
            response(first_page, returncode=1),
            response({"data": {"viewer": page()}}),
            account,
            response({"data": {"viewer": page(pr(3, mergeable="CONFLICTING"))}}),
            response({"data": {"viewer": page()}}),
        ]

        with TemporaryDirectory() as folder:
            state = Path(folder)
            store = AlertStore(state)
            unseen_key = "github:example:owner/repo#2:conflict"
            store.record(unseen_key, "Merge conflict on an unreadable pull request")
            first = monitor_pull_requests(state, max_pages=1)
            second = monitor_pull_requests(state, max_pages=1)

            self.assertEqual(first["checked"], 1)
            self.assertEqual(first["status"], "partial")
            self.assertEqual(second["checked"], 1)
            self.assertEqual(second["cycle_checked"], 2)
            self.assertEqual(second["status"], "partial")
            self.assertFalse(second["complete"])
            self.assertTrue(first["merged_complete"])
            self.assertTrue(second["merged_complete"])
            self.assertIn("after=next", run.call_args_list[-2].args[0])
            self.assertEqual(
                {alert["key"] for alert in store.list(active_only=True)},
                {
                    "github:example:owner/repo#1:conflict",
                    unseen_key,
                    "github:example:owner/repo#3:conflict",
                },
            )

    @patch("oss_sweep.alerts.subprocess.run")
    def test_partial_inventory_still_rejects_other_graphql_errors(self, run):
        payload = {
            "data": {"viewer": page(pr(), None, next_page="next")},
            "errors": [
                {"type": "INTERNAL", "path": ["viewer", "pullRequests", "nodes", 1]},
                {"type": "RATE_LIMITED"},
            ],
        }
        run.return_value = subprocess.CompletedProcess([], 1, json.dumps(payload).encode())
        with self.assertRaises(GitHubError):
            GitHubPullRequests().inventory(None, "2026-01-01T00:00:00Z")

    @patch("oss_sweep.alerts.subprocess.run")
    def test_gateway_timeout_reduces_page_without_skipping_or_retrying_quota(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 1, b"", b"gh: HTTP 502"),
            subprocess.CompletedProcess(
                [], 0, json.dumps({"data": {"viewer": page()}}).encode()
            ),
            subprocess.CompletedProcess([], 1, b"", b"gh: HTTP 429"),
        ]
        client = GitHubPullRequests()
        client.inventory("cursor", "2026-01-01T00:00:00Z")
        self.assertIn("size=50", run.call_args_list[0].args[0])
        self.assertIn("size=25", run.call_args_list[1].args[0])
        self.assertIn("after=cursor", run.call_args_list[1].args[0])
        with self.assertRaises(GitHubError):
            client.inventory("next", "2026-01-01T00:00:00Z")
        self.assertEqual(run.call_count, 3)
