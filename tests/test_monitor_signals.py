from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
import io
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from oss_sweep import cli
from oss_sweep.alerts import AlertStore, monitor_pull_requests
from oss_sweep.github import GitHubError
from test_alerts import FakeGitHub, comment, page, pr, timeline


def stamp(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def note(identity, body="Does this follow our policy?", reviewer="owner", **options):
    item = comment(identity, **options)
    item["author"]["login"] = reviewer
    item["bodyText"] = body
    return item


class WithMerged(FakeGitHub):
    def __init__(self, merged, *opened):
        super().__init__({None: page(*opened)})
        self.recent = merged
        self.reads = []

    def merged(self, after, since):
        self.reads.append(after)
        response = self.recent[after]
        if isinstance(response, Exception):
            raise response
        return response


def closed(*events, number=1, age=2):
    return {
        "number": number,
        "repository": {"nameWithOwner": "owner/repo"},
        "title": "Improve decoding",
        "mergedAt": stamp(age),
        "updatedAt": stamp(0),
        "timelineItems": {"nodes": list(events)},
    }


def revert(number=1, state="MERGED"):
    return {
        "id": "xref",
        "createdAt": stamp(1),
        "__typename": "CrossReferencedEvent",
        "isCrossRepository": False,
        "source": {
            "__typename": "PullRequest",
            "title": f'Revert "Improve decoding (#{number})"',
            "number": 25,
            "state": state,
        },
    }


class MonitorSignals(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = AlertStore(self.root)
        self.inbox = self.root / "report.html"

    def run_scan(self, *pulls, **options):
        return monitor_pull_requests(
            self.root, client=FakeGitHub({None: page(*pulls)}), **options
        )

    def merged(self, *items, **options):
        return monitor_pull_requests(
            self.root, client=WithMerged({None: page(*items)}), **options
        )

    @patch("oss_sweep.alerts._notify_desktop", return_value=True)
    def test_group_matching_questions_keep_separate_links_and_resolution(self, notify):
        pulls = [pr(i, discussion=timeline(note(f"id{i}"))) for i in range(1, 4)]
        pulls[1]["timelineItems"]["nodes"][0]["bodyText"] = (
            "Does THIS follow   our policy?"
        )
        first = self.run_scan(*pulls, desktop=True, inbox=self.inbox)
        self.assertEqual(len(first["alerts"]), 3)
        text = notify.call_args.args[0]
        self.assertIn("Repeated feedback on 3 PRs (#1, #2, #3)", text)
        self.assertNotIn("Review a recent maintainer comment", text)
        html = self.inbox.read_text(encoding="utf-8")
        self.assertIn("Same request on 3 PRs", html)
        for n in range(1, 4):
            self.assertIn(f'href="https://github.com/owner/repo/pull/{n}"', html)
        self.assertNotIn("Does this follow", html + text + str(first))
        pulls[0]["timelineItems"] = timeline(note("reply", own=True))
        pulls[1]["timelineItems"] = timeline(note("duplicate"))
        self.assertEqual(
            self.run_scan(*pulls, desktop=True, inbox=self.inbox)["alerts"], []
        )
        self.assertIn("Same request on 2 PRs", self.inbox.read_text(encoding="utf-8"))
        self.assertEqual(len(self.store.list(active_only=True)), 2)
        notify.assert_called_once()

    def test_groups_never_cross_reviewer_project_or_account(self):
        a, b, c = [
            pr(
                i,
                discussion=timeline(
                    note(str(i), reviewer="other" if i == 3 else "owner")
                ),
            )
            for i in range(1, 4)
        ]
        b["repository"]["nameWithOwner"] = "owner/other"
        self.run_scan(a, b, c, inbox=self.inbox)
        self.assertNotIn(
            "Repeated reviewer feedback", self.inbox.read_text(encoding="utf-8")
        )
        monitor_pull_requests(
            self.root,
            client=FakeGitHub({None: page(account="other")}),
            inbox=self.inbox,
        )
        self.assertNotIn("/pull/", self.inbox.read_text(encoding="utf-8"))
        self.assertEqual(len(self.store.list(active_only=True)), 3)

    def test_draft_request_specific_to_current_state(self):
        pull = pr(
            discussion=timeline(note("draft", "Please convert this PR to a draft."))
        )
        self.assertEqual(len(self.run_scan(pull)["alerts"]), 1)
        pull["isDraft"] = True
        self.run_scan(pull, include_drafts=True)
        self.assertEqual(self.store.list(active_only=True), [])
        pull["timelineItems"] = timeline(
            note("more", "Please convert this PR to a draft and add tests.")
        )
        self.assertEqual(len(self.run_scan(pull, include_drafts=True)["alerts"]), 1)

    def test_commit_and_approval_preserve_unrelated_requests_and_formal_blocks(self):
        item = note("review", review=True, days_ago=2)
        item["commit"] = {"oid": "b" * 40}
        pull = pr(review="CHANGES_REQUESTED", discussion=timeline(item))
        self.assertEqual(
            [a["key"].split(":")[-1] for a in self.run_scan(pull)["alerts"]],
            ["changes", "discussion"],
        )
        pull["commits"]["nodes"][0]["commit"]["committedDate"] = stamp(1)
        pull["timelineItems"] = timeline(note("refresh", "Please rebase.", days_ago=2))
        self.assertEqual(self.run_scan(pull)["alerts"], [])
        approval = note("approved", review=True)
        approval["state"] = "APPROVED"
        pull["timelineItems"] = timeline(note("issue", days_ago=1), approval)
        self.assertEqual(self.run_scan(pull)["alerts"], [])
        approval["author"]["login"] = "someone-else"
        self.assertEqual(len(self.run_scan(pull)["alerts"]), 1)

    def test_inline_review_only_follows_active_thread(self):
        review = note("review", "", review=True)
        review["comments"] = {"totalCount": 1}
        thread = {
            "isResolved": False,
            "isOutdated": False,
            "comments": {"nodes": [note("inline")]},
        }
        pull = pr(discussion=timeline(review))
        pull["reviewThreads"] = {"nodes": [thread]}
        self.assertEqual(len(self.run_scan(pull)["alerts"]), 1)
        thread["isResolved"] = True
        self.run_scan(pull)
        self.assertEqual(self.store.list(active_only=True), [])
        thread.update(
            isResolved=False, isOutdated=True, comments={"nodes": [note("old")]}
        )
        self.assertEqual(self.run_scan(pull)["alerts"], [])
        thread.update(isOutdated=False, comments={"nodes": [note("own", own=True)]})
        self.assertEqual(self.run_scan(pull)["alerts"], [])

    def test_stale_open_checkpoint_restarts_without_dropping_history(self):
        self.run_scan(pr(checks="FAILURE"))
        client = FakeGitHub({None: page(pr(2), next_page="tail")})
        monitor_pull_requests(self.root, client=client, max_pages=1)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE monitor_progress SET saved_at=1")
        result = self.run_scan(pr(checks="SUCCESS"))
        self.assertTrue(result["complete"])
        self.assertEqual(result["cycle_checked"], 1)
        self.assertIsNotNone(self.store.list()[0]["resolved_at"])

    def test_bad_checkpoint_cannot_clear_a_worker_alert(self):
        worker = self.store.record("worker:error", "Retry")
        for invalid in ("{", '{"github:example:owner/repo#3":[1]}'):
            client = FakeGitHub({None: page(pr(2), next_page="tail"), "tail": page()})
            monitor_pull_requests(self.root, client=client, max_pages=1)
            with closing(sqlite3.connect(self.store.path)) as db, db:
                db.execute("UPDATE monitor_progress SET pending=?", (invalid,))
            client.pages[None] = page()
            result = monitor_pull_requests(self.root, client=client)
            self.assertTrue(result["complete"])
            self.assertEqual(self.store.list(active_only=True), [worker])

    def test_confirmed_merge_clears_stale_open_alert_before_inventory_ends(self):
        self.run_scan(pr(checks="FAILURE"))
        client = WithMerged({None: page(closed(revert(state="OPEN")))})
        client.pages[None] = page(pr(2), next_page="tail")
        result = monitor_pull_requests(self.root, client=client, max_pages=1)
        self.assertFalse(result["complete"])
        self.assertEqual(len(self.store.list(active_only=True)), 1)
        proposed = result["alerts"][0]
        self.assertIn("Proposed revert", proposed["message"])
        self.store.acknowledge(proposed["id"])
        client.pages["tail"] = page()
        client.recent[None] = page(closed(revert()))
        confirmed = monitor_pull_requests(self.root, client=client)
        self.assertIn("Merged revert", confirmed["alerts"][0]["message"])

    def test_malformed_nested_evidence_preserves_previous_alert_and_progress(self):
        self.run_scan(pr(discussion=timeline(note("reviewer"))))
        invalid = pr()
        invalid["reviewThreads"] = {
            "nodes": [{"isResolved": False, "comments": "malformed"}]
        }
        result = self.run_scan(invalid)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(self.store.list(active_only=True)), 1)
        ref = revert()
        ref["source"] = "malformed"
        result = self.merged(closed(ref))
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["merged_complete"])

    def test_regression_and_linked_revert_survive_until_acknowledged(self):
        changed = closed(
            note("regression", "This introduced a slowdown of about 5%."), revert()
        )
        first = self.merged(changed, inbox=self.inbox)
        alerts = first["alerts"]
        self.assertEqual(len(alerts), 2)
        self.assertTrue(
            any("Merged revert linked by PR #25" in row["message"] for row in alerts)
        )
        self.assertTrue(first["merged_complete"])
        html = self.inbox.read_text(encoding="utf-8")
        self.assertIn("After merge", html)
        self.assertIn("Possible regression", html)
        self.assertIn("Linked revert", html)
        self.assertIn(f"ID {alerts[0]['id']}", html)
        self.assertEqual(self.merged(changed)["alerts"], [])
        self.run_scan()
        self.merged()
        self.assertEqual(len(self.store.list(active_only=True)), 2)
        for row in alerts:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    cli.main(
                        [
                            "--json",
                            "--state-dir",
                            str(self.root),
                            "alerts",
                            "--acknowledge",
                            str(row["id"]),
                        ]
                    ),
                    0,
                )
        self.assertEqual(self.merged(changed)["alerts"], [])
        self.assertEqual(self.store.list(active_only=True), [])
        new = closed(note("another", "This broke initialization."))
        self.assertEqual(len(self.merged(new)["alerts"]), 1)
        self.merged(changed)
        self.assertEqual(len(self.store.list(active_only=True)), 1)
        with self.assertRaises(ValueError):
            self.store.acknowledge(alerts[0]["id"])
        worker = self.store.record("worker:error", "Check worker")
        with self.assertRaises(ValueError):
            self.store.acknowledge(worker["id"])

    def test_premerge_old_negated_bot_own_and_unrelated_events_are_quiet(self):
        other = revert()
        other["isCrossRepository"] = True
        result = self.merged(
            closed(
                note("earlier", "Regression", days_ago=3),
                note("clean", "No performance regression."),
                note("automated", "Failure", bot=True),
                note("ours", "Crash", own=True),
                note("outsider", "Slower", owner=False),
                other,
                revert(10),
                revert(state="CLOSED"),
            ),
            closed(note("expired", "Regression", days_ago=35), number=2, age=40),
        )
        self.assertEqual(result["alerts"], [])
        self.assertEqual(result["status"], "ok")

    def test_unverified_account_never_combines_stored_profiles(self):
        self.run_scan(pr(checks="FAILURE"))
        client = WithMerged({})
        with patch.object(client, "account", side_effect=GitHubError("Sign in")):
            monitor_pull_requests(self.root, client=client, inbox=self.inbox)
        page_text = self.inbox.read_text(encoding="utf-8")
        self.assertNotIn("/pull/", page_text)
        self.assertIn("account unavailable", page_text)
        self.assertEqual(len(self.store.list(active_only=True)), 1)

    def test_one_missing_check_does_not_hide_unrelated_reverts(self):
        incomplete = pr(222)
        incomplete["commits"] = None
        client = WithMerged({None: page(closed(revert()))}, incomplete)
        result = monitor_pull_requests(self.root, client=client)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(client.reads, [None])
        self.assertTrue(result["merged_complete"])
        self.assertTrue(any(row["key"].endswith(":revert") for row in result["alerts"]))

    def test_open_transport_failure_stops_subsequent_merged_requests(self):
        client = WithMerged({None: page(closed(revert()))})
        with patch.object(client, "inventory", side_effect=GitHubError("Quota")):
            result = monitor_pull_requests(self.root, client=client)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(client.reads, [])

    def test_open_alerts_survive_post_merge_failure_and_account_change(self):
        for result in (GitHubError("Quota"), page(closed(revert()), account="other")):
            monitor = WithMerged({None: result}, pr(checks="FAILURE"))
            self.assertEqual(
                monitor_pull_requests(self.root, client=monitor)["status"], "partial"
            )
            self.assertEqual(len(self.store.list(active_only=True)), 1)
        client = WithMerged({}, pr())
        self.assertEqual(
            monitor_pull_requests(self.root, client=client, skip_merged=True)["status"],
            "ok",
        )
        self.assertEqual(client.reads, [])

    def test_merged_cursor_resumes_after_revisiting_freshest_page(self):
        data = {
            None: page(closed(number=1), next_page="two"),
            "two": page(closed(number=2), next_page="three"),
            "three": page(closed(revert(3), number=3)),
        }
        client = WithMerged(data)
        with patch("oss_sweep.alerts._MERGED_PAGES", 2):
            first = monitor_pull_requests(self.root, client=client)
            self.assertFalse(first["merged_complete"])
            second = monitor_pull_requests(self.root, client=client)
            self.assertTrue(second["merged_complete"])
        self.assertEqual(client.reads, [None, "two", None, "three"])
        self.assertEqual(len(second["alerts"]), 1)
