import contextlib
import io
import json
import unittest
from unittest.mock import patch

from oss_sweep.cli import main
from oss_sweep.github import GitHubClient, GitHubError


REPO = "owner/example"
PHRASE = "probability_negate_constant"
MERGED = "2026-11-28T22:03:43Z"


def pull_request(number, state, *, merged_at=None):
    return {
        "number": number, "title": f"PR {number}", "state": state,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "pull_request": {"merged_at": merged_at},
    }


class PullRequestSearchTests(unittest.TestCase):
    def test_cli_reports_merged_open_and_closed_matches_without_an_issue_number(self):
        client = GitHubClient()
        results = {
            "total_count": 4, "incomplete_results": False,
            "items": [pull_request(788, "closed", merged_at=MERGED),
                      pull_request(703, "open"), pull_request(600, "closed")],
        }
        public = {"full_name": REPO, "private": False, "archived": False, "disabled": False}
        stdout = io.StringIO()
        with (patch("oss_sweep.cli.GitHubClient", return_value=client),
              patch.object(client, "get", return_value=public),
              patch.object(client, "get_with_link", return_value=(results, None)) as search,
              contextlib.redirect_stdout(stdout)):
            code = main(["--json", "pr-search", REPO, PHRASE, "--limit", "3"])
        self.assertEqual(code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual([item["state"] for item in report["pull_requests"]], ["merged", "open", "closed"])
        self.assertEqual(report["pull_requests"][0]["merged_at"], MERGED)
        self.assertEqual(report["next_page"], 2)
        self.assertFalse(report["complete"])
        self.assertEqual(search.call_args.args[1]["q"], f'repo:{REPO} is:pr in:title,body "{PHRASE}"')

    def test_limits_search_to_requested_public_repository(self):
        client = GitHubClient()
        unrelated = pull_request(788, "closed", merged_at=MERGED)
        unrelated["html_url"] = "https://github.com/unrelated/project/pull/788"
        results = {"total_count": 1, "incomplete_results": False, "items": [unrelated]}
        public = {"full_name": REPO, "private": False, "archived": False, "disabled": False}
        with patch.object(client, "get", return_value=public), patch.object(client, "get_with_link", return_value=(results, None)):
            with self.assertRaises(GitHubError):
                client.search_pull_requests(REPO, PHRASE)

    def test_rejects_a_phrase_that_could_add_search_qualifiers(self):
        client = GitHubClient()
        with patch.object(client, "get") as get:
            with self.assertRaises(ValueError):
                client.search_pull_requests(REPO, 'term" repo:unrelated/project')
        get.assert_not_called()
