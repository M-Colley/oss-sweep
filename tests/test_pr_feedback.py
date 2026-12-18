import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from oss_sweep.cli import main
from oss_sweep.github import GitHubClient, GitHubError
from oss_sweep.pr_feedback import read_pull_request_feedback


REPO = "owner/example"
BASE = f"/repos/{REPO}"
STAMP = "2026-12-01T10:15:00Z"
NEXT = '<https://api.github.com/repositories/1/items?page=2>; rel="next"'


def search_result(number=4, **overrides):
    item = {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "user": {"login": "Contributor"}, "state": "closed", "title": "Fix an estimator",
            "pull_request": {"merged_at": STAMP}}
    item.update(overrides)
    return item


def pull_result(number=4, **overrides):
    item = search_result(number)
    item["merged_at"] = item.pop("pull_request")["merged_at"]
    item.update(overrides)
    return item


def feedback_item(identity, body="Please cover an empty input.", **overrides):
    item = {"id": identity, "user": {"login": "Maintainer"}, "body": body, "created_at": STAMP}
    item.update(overrides)
    return item


def client_for(pages):
    responses = {(BASE, 1): ({"full_name": REPO, "private": False, "archived": False,
                             "disabled": False}, None), **pages}
    client = GitHubClient()

    def open_request(request, timeout):
        url = urlsplit(request.full_url)
        assert url.hostname == "api.github.com"
        assert request.get_method() == "GET"
        query = parse_qs(url.query)
        if url.path == "/search/issues":
            assert query["q"] == [f"repo:{REPO} is:pr author:contributor"]
        key = (url.path, int(query.get("page", ["1"])[0]))
        payload, link = responses[key]
        if isinstance(payload, HTTPError):
            raise payload
        response = io.BytesIO(json.dumps(payload).encode())
        response.headers = {"Link": link} if link else {}
        return response

    client._opener.open = open_request
    return client


class PullRequestFeedbackTests(unittest.TestCase):
    def test_reads_each_source_and_follows_a_short_page(self):
        client = client_for({
            ("/search/issues", 1): ({"total_count": 1, "incomplete_results": False,
                                     "items": [search_result()]}, None),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], NEXT),
            (f"{BASE}/issues/4/comments", 2): ([feedback_item(11, user=None)], None),
            (f"{BASE}/pulls/4/reviews", 1): ([
                feedback_item(12, "", submitted_at=STAMP, state="CHANGES_REQUESTED"),
                feedback_item(13, "Unsubmitted", state="PENDING"),
            ], None),
            (f"{BASE}/pulls/4/comments", 1): ([
                feedback_item(14, path="stats.py", line=None, original_line=40, in_reply_to_id=9),
            ], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor")
        self.assertTrue(result["complete"])
        pr = result["pull_requests"][0]
        self.assertTrue(pr["merged"])
        sources = pr["feedback"]
        self.assertEqual(sources["conversation"]["pages"], 2)
        self.assertEqual([item["author"] for item in sources["conversation"]["items"]], ["Maintainer", None])
        self.assertEqual(len(sources["reviews"]["items"]), 1)
        self.assertEqual(sources["reviews"]["items"][0]["state"], "CHANGES_REQUESTED")
        inline = sources["inline"]["items"][0]
        self.assertEqual(inline["original_line"], 40)
        self.assertEqual(inline["in_reply_to_id"], 9)
        self.assertEqual(inline["url"], f"https://github.com/{REPO}/pull/4#discussion_r14")

    def test_keeps_other_feedback_when_a_source_fails_or_reaches_its_bound(self):
        missing = HTTPError("https://api.github.com", 404, "not found", {}, io.BytesIO())
        client = client_for({
            ("/search/issues", 1): ({"total_count": 2, "incomplete_results": True,
                                     "items": [search_result()]}, NEXT),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10, "x" * 1501)], NEXT),
            (f"{BASE}/pulls/4/reviews", 1): (missing, None),
            (f"{BASE}/pulls/4/comments", 1): ([feedback_item(14, path="stats.py")], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor", max_pages=1)
        self.assertFalse(result["complete"])
        self.assertTrue(result["search"]["incomplete_results"])
        self.assertEqual(result["search"]["next_page"], 2)
        sources = result["pull_requests"][0]["feedback"]
        self.assertEqual(sources["conversation"]["next_page"], 2)
        self.assertTrue(sources["conversation"]["items"][0]["body_truncated"])
        self.assertIn("HTTP 404", sources["reviews"]["error"])
        self.assertTrue(sources["inline"]["complete"])

    def test_malformed_pagination_marks_only_the_affected_source_incomplete(self):
        invalid = '<https://api.github.com/repositories/1/items?page=1>; rel="prev", <unterminated; rel="next"'
        client = client_for({
            ("/search/issues", 1): ({"total_count": 1, "incomplete_results": False,
                                     "items": [search_result()]}, None),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], NEXT),
            (f"{BASE}/issues/4/comments", 2): ([feedback_item(11)], invalid),
            (f"{BASE}/pulls/4/reviews", 1): ([], None),
            (f"{BASE}/pulls/4/comments", 1): ([], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor")
        self.assertFalse(result["complete"])
        sources = result["pull_requests"][0]["feedback"]
        self.assertFalse(sources["conversation"]["complete"])
        self.assertEqual(sources["conversation"]["next_page"], 2)
        self.assertEqual([item["id"] for item in sources["conversation"]["items"]], [10])
        self.assertIn("Malformed GitHub pagination", sources["conversation"]["error"])
        self.assertTrue(sources["reviews"]["complete"])
        self.assertTrue(sources["inline"]["complete"])

    def test_access_error_preserves_read_pages_and_stops_later_sources(self):
        for code, headers in ((429, {}), (403, {"Retry-After": "60"}),
                              (403, {"X-RateLimit-Remaining": "0"}),
                              (403, {"X-RateLimit-Remaining": "99"}), (403, {})):
            with self.subTest(code=code, headers=headers):
                throttled = HTTPError("https://api.github.com", code, "rate limited", headers, io.BytesIO())
                client = client_for({
                    ("/search/issues", 1): ({"total_count": 2, "incomplete_results": False,
                                             "items": [search_result(), search_result(5)]}, None),
                    (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], NEXT),
                    (f"{BASE}/issues/4/comments", 2): (throttled, None),
                })
                result = read_pull_request_feedback(client, REPO, "contributor")
                self.assertFalse(result["complete"])
                self.assertEqual(result["requests"]["used"], 4)
                self.assertIn(f"HTTP {code}", result["requests"]["stop_reason"])
                first, second = result["pull_requests"]
                self.assertEqual(first["feedback"]["conversation"]["items"][0]["id"], 10)
                self.assertEqual(first["feedback"]["conversation"]["next_page"], 2)
                self.assertIn("unread", first["feedback"]["reviews"])
                self.assertTrue(all("unread" in source for source in second["feedback"].values()))

    def test_rate_limit_before_search_results_is_explicit(self):
        throttled = HTTPError("https://api.github.com", 429, "rate limited", {}, io.BytesIO())
        client = client_for({("/search/issues", 1): (throttled, None)})
        result = read_pull_request_feedback(client, REPO, "contributor")
        self.assertFalse(result["complete"])
        self.assertEqual(result["requests"]["used"], 2)
        self.assertIsNone(result["search"]["total_matches"])
        self.assertIn("HTTP 429", result["search"]["error"])

    def test_request_budget_keeps_unread_sources_explicit(self):
        client = client_for({
            ("/search/issues", 1): ({"total_count": 1, "incomplete_results": False,
                                     "items": [search_result()]}, None),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], None),
        })
        with patch("oss_sweep.pr_feedback._REQUEST_LIMIT", 3):
            result = read_pull_request_feedback(client, REPO, "contributor")
        self.assertEqual(result["requests"]["used"], 3)
        self.assertIn("request limit", result["requests"]["stop_reason"])
        self.assertFalse(result["complete"])
        sources = result["pull_requests"][0]["feedback"]
        self.assertTrue(sources["conversation"]["complete"])
        self.assertIn("unread", sources["inline"])

    def test_search_skips_other_authors_and_keeps_matching_feedback(self):
        client = client_for({
            ("/search/issues", 1): ({"total_count": 3, "incomplete_results": False, "items": [
                search_result(),
                search_result(5, user={"login": "Copilot"}),
                search_result(6),
            ]}, None),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], None),
            (f"{BASE}/pulls/4/reviews", 1): ([], None),
            (f"{BASE}/pulls/4/comments", 1): ([], None),
            (f"{BASE}/issues/6/comments", 1): ([], None),
            (f"{BASE}/pulls/6/reviews", 1): ([
                feedback_item(12, submitted_at=STAMP, state="CHANGES_REQUESTED"),
            ], None),
            (f"{BASE}/pulls/6/comments", 1): ([], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor", limit=3)
        self.assertTrue(result["complete"])
        self.assertEqual(result["requests"]["used"], 8)
        self.assertEqual(result["search"]["total_matches"], 3)
        self.assertIsNone(result["search"]["next_page"])
        self.assertEqual(result["search"]["skipped_author_matches"], [
            {"number": 5, "author": "Copilot", "url": f"https://github.com/{REPO}/pull/5"},
        ])
        first, last = result["pull_requests"]
        self.assertEqual((first["number"], last["number"]), (4, 6))
        self.assertEqual(first["feedback"]["conversation"]["items"][0]["id"], 10)
        self.assertEqual(last["feedback"]["reviews"]["items"][0]["id"], 12)

    def test_search_still_rejects_malformed_or_repeated_other_author_items(self):
        other = search_result(user={"login": "Copilot"})
        for matches, error in (
            ([search_result(user=None)], "Malformed GitHub pull request author"),
            ([dict(other, html_url="https://github.com/other/example/pull/4")],
             "Malformed GitHub pull request"),
            ([other, other], "Repeated GitHub pull request"),
        ):
            with self.subTest(error=error):
                client = client_for({
                    ("/search/issues", 1): ({"total_count": len(matches),
                                             "incomplete_results": False, "items": matches}, None),
                })
                with self.assertRaisesRegex(GitHubError, error):
                    read_pull_request_feedback(client, REPO, "contributor")

    def test_cli_reports_skipped_authors_and_keeps_partial_metadata(self):
        client = client_for({
            ("/search/issues", 1): ({"total_count": 2, "incomplete_results": True,
                                     "items": [search_result(user={"login": "Copilot"})]}, NEXT),
        })
        with patch("oss_sweep.cli.GitHubClient", return_value=client):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["pr-feedback", REPO, "--author", "contributor", "--limit", "1"]), 2)
        self.assertIn("Skipped #4 by Copilot", output.getvalue())
        self.assertIn("incomplete search results", output.getvalue())
        self.assertIn("--page 2", output.getvalue())

    def test_cli_reports_partial_search_without_configuration_or_state(self):
        client = client_for({
            ("/search/issues", 2): ({"total_count": 1, "incomplete_results": False,
                                     "items": []}, None),
        })
        with TemporaryDirectory() as directory, patch("oss_sweep.cli.GitHubClient", return_value=client):
            state = Path(directory) / "state"
            config = Path(directory) / "no-config.toml"
            args = ["--state-dir", str(state), "--config", str(config), "pr-feedback",
                    REPO, "--author", "contributor", "--page", "2"]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--json", *args]), 2)
            event = json.loads(output.getvalue())
            self.assertEqual(event["status"], "pr_feedback_checked")
            self.assertFalse(event["complete"])
            self.assertFalse(state.exists())

    def test_no_search_matches_reports_complete_with_a_readable_summary(self):
        client = client_for({
            ("/search/issues", 1): ({"total_count": 0, "incomplete_results": False,
                                     "items": []}, None),
        })
        with patch("oss_sweep.cli.GitHubClient", return_value=client):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["pr-feedback", REPO, "--author", "contributor"]), 0)
        self.assertIn("0 matching pull requests", output.getvalue())

    def test_known_number_reads_feedback_without_search_or_duplicate_requests(self):
        client = client_for({
            (f"{BASE}/pulls/4", 1): (pull_result(), None),
            (f"{BASE}/issues/4/comments", 1): ([feedback_item(10)], None),
            (f"{BASE}/pulls/4/reviews", 1): ([], None),
            (f"{BASE}/pulls/4/comments", 1): ([], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor", numbers=[4, 4])
        self.assertTrue(result["complete"])
        self.assertNotIn("search", result)
        self.assertEqual(result["selection"], {"numbers": [4], "errors": []})
        self.assertEqual(result["requests"]["used"], 5)
        pr, = result["pull_requests"]
        self.assertTrue(pr["merged"])
        self.assertEqual(pr["feedback"]["conversation"]["items"][0]["id"], 10)

    def test_known_numbers_keep_author_and_repository_checks_and_report_partial_coverage(self):
        client = client_for({
            (f"{BASE}/pulls/4", 1): (pull_result(user={"login": "other"}), None),
            (f"{BASE}/pulls/5", 1): (pull_result(5, html_url="https://github.com/other/example/pull/5"), None),
            (f"{BASE}/pulls/6", 1): (pull_result(6, merged_at=None, state="open"), None),
            (f"{BASE}/issues/6/comments", 1): ([], None),
            (f"{BASE}/pulls/6/reviews", 1): ([], None),
            (f"{BASE}/pulls/6/comments", 1): ([], None),
        })
        result = read_pull_request_feedback(client, REPO, "contributor", numbers=[4, 5, 6])
        self.assertFalse(result["complete"])
        errors = result["selection"]["errors"]
        self.assertEqual([error["number"] for error in errors], [4, 5])
        self.assertIn("requested author", errors[0]["error"])
        self.assertEqual([pr["number"] for pr in result["pull_requests"]], [6])

    def test_known_number_stops_on_rate_limit_and_marks_later_selection_unread(self):
        throttled = HTTPError("https://api.github.com", 429, "rate limited", {}, io.BytesIO())
        client = client_for({(f"{BASE}/pulls/4", 1): (throttled, None)})
        result = read_pull_request_feedback(client, REPO, "contributor", numbers=[4, 5])
        self.assertFalse(result["complete"])
        self.assertEqual(result["requests"]["used"], 2)
        self.assertIn("HTTP 429", result["requests"]["stop_reason"])
        self.assertEqual([error["number"] for error in result["selection"]["errors"]], [4, 5])

    def test_cli_renders_the_read_for_known_numbers(self):
        client = client_for({
            (f"{BASE}/pulls/4", 1): (pull_result(), None),
            (f"{BASE}/issues/4/comments", 1): ([], None),
            (f"{BASE}/pulls/4/reviews", 1): ([], None),
            (f"{BASE}/pulls/4/comments", 1): ([], None),
        })
        output = io.StringIO()
        with patch("oss_sweep.cli.GitHubClient", return_value=client), contextlib.redirect_stdout(output):
            self.assertEqual(main(["pr-feedback", REPO, "--author", "contributor", "--pull-request", "4"]), 0)
        self.assertIn("Selected pull requests #4.", output.getvalue())
        self.assertIn("Conversation read", output.getvalue())


if __name__ == "__main__":
    unittest.main()
