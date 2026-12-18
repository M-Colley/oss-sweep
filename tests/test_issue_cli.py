"""Issue inventory through proposal review, with SQLite and synthetic GitHub data."""

from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shlex
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import cli, providers
from oss_sweep.config import DEFAULT_CONFIG
from oss_sweep.github import GitHubClient, GitHubError, GitHubRateLimitError
from oss_sweep.issues import IssueCatalog
from oss_sweep.presentation import render
from oss_sweep.queue import TaskQueue
from oss_sweep.tasks import validate_task


REPOSITORY = "owner/example"
STAMP = "2026-11-15T10:20:30Z"


class FixtureGitHub(GitHubClient):
    def __init__(self, count=3):
        self.items = [{"number": number, "title": f"Fractional mean {number}",
                       "body": "src/average.py truncates the mean of [1, 2].", "state": "open",
                       "html_url": f"https://github.com/{REPOSITORY}/issues/{number}",
                       "labels": [{"name": "bug"}], "comments": 0, "updated_at": STAMP}
                      for number in range(1, count + 1)]
        self.files = {"README.md": "Synthetic research library\n",
                      "src/average.py": "def mean(values):\n    return sum(values) // len(values)\n"}
        self.base_sha = "a" * 40
        self.pages, self.snapshots, self.blobs = [], 0, 0
        self.snapshot_branches = []
        self.fail_page = None
        self.repository_settings = {}

    def get(self, path, params=None):
        if path == f"/repos/{REPOSITORY}":
            return {"full_name": REPOSITORY, "private": False, "archived": False, "disabled": False,
                    **self.repository_settings}
        if path.startswith(f"/repos/{REPOSITORY}/issues/"):
            number = int(path.rsplit("/", 1)[-1])
            item = next((item for item in self.items if item["number"] == number), None)
            if item is None:
                raise GitHubError("GitHub returned HTTP 404; no retry was made")
            return item
        raise AssertionError(f"Unexpected synthetic request: {path}")

    def get_list(self, path, params=None):
        if path.endswith("/comments"):
            return []
        self.pages.append(params["page"])
        if params["page"] == self.fail_page:
            raise GitHubRateLimitError("GitHub returned HTTP 429; no retry was made")
        items = [item for item in self.items if params["state"] == "all" or item["state"] == params["state"]]
        if params.get("labels"):
            labels = set(params["labels"].casefold().split(","))
            items = [item for item in items if labels.issubset({label["name"].casefold() for label in item["labels"]})]
        if params["direction"] == "desc":
            items.reverse()
        offset = (params["page"] - 1) * params["per_page"]
        return items[offset:offset + params["per_page"]]

    def snapshot(self, repository, *, base_branch=None):
        self.snapshots += 1
        self.snapshot_branches.append(base_branch)
        if base_branch == "missing":
            raise GitHubError("GitHub returned HTTP 404")
        if base_branch not in (None, "dev"):
            raise AssertionError(f"Unexpected synthetic base branch: {base_branch}")
        entries = []
        for path, content in self.files.items():
            raw = content.encode()
            digest = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            entries.append({"path": path, "sha": digest, "size": len(raw), "mode": "100644", "type": "blob"})
        return {"license": {"spdx_id": "MIT"}}, self.base_sha, {"tree": entries, "truncated": False}

    def blob(self, repository, sha, max_bytes):
        self.blobs += 1
        for content in self.files.values():
            raw = content.encode()
            if hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == sha:
                return content
        raise AssertionError("Unknown synthetic blob")


class IssueCLIIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config, self.state = self.root / "policy.toml", self.root / "state"
        self.github = FixtureGitHub()
        factory = patch.object(cli, "GitHubClient", return_value=self.github)
        factory.start()
        self.addCleanup(factory.stop)

    def invoke(self, *arguments, human=False):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli.main(["--config", str(self.config), "--state-dir", str(self.state),
                             *([] if human else ["--json"]), *map(str, arguments)])
        text = output.getvalue() or error.getvalue()
        return code, text if human else json.loads(text)

    def test_configured_issue_exclusion_skips_work_without_spending_a_slot(self):
        self.config.write_text(DEFAULT_CONFIG + '\n[issues]\nexclude = ["OWNER/Example#1"]\n', encoding="utf-8")
        options = ("issues", REPOSITORY, "--all", "--prepare", "--skip-linked-prs", "--max-tasks", "1", "--dry-run")
        with patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])) as lookup:
            code, report = self.invoke(*options)

        self.assertEqual(code, 0, report)
        self.assertEqual([skipped["issue"] for skipped in report["skipped"]], [1])
        self.assertEqual([task["issue"] for task in report["tasks"]], [2])
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(report["deferred_issues"], 1)

    def test_configured_issue_exclusion_applies_to_inventory_and_cached_preparation(self):
        self.config.write_text(DEFAULT_CONFIG + '\n[issues]\nexclude = ["owner/example#1"]\n', encoding="utf-8")
        code, inventory = self.invoke("issues", REPOSITORY, "--all")
        self.assertEqual(code, 0, inventory)
        self.assertEqual([item["number"] for item in inventory["repositories"][0]["issues"]], [2, 3])

        code, cached = self.invoke("issues", REPOSITORY, "--from-cache", "--issue", "1", "--prepare")
        self.assertEqual(code, 0, cached)
        self.assertEqual(cached["skipped"][0]["issue"], 1)
        self.assertEqual(cached["tasks"], [])
        self.assertEqual(self.github.snapshots, 0)

    def test_invalid_issue_exclusion_stops_before_scanning(self):
        self.config.write_text(DEFAULT_CONFIG + '\n[issues]\nexclude = ["owner/example#0"]\n', encoding="utf-8")
        code, report = self.invoke("issues", REPOSITORY, "--all", human=True)
        self.assertNotEqual(code, 0)
        self.assertIn("issues.exclude", report)
        self.assertEqual(self.github.pages, [])

    def test_explicitly_selected_excluded_issue_is_never_fetched(self):
        self.config.write_text(DEFAULT_CONFIG + '\n[issues]\nexclude = ["owner/example#4"]\n', encoding="utf-8")
        code, report = self.invoke("issues", REPOSITORY, "--issue", "4", "--issue", "2", "--prepare")

        self.assertEqual(code, 0, report)
        self.assertEqual([item["issue"] for item in report["skipped"]], [4])
        self.assertEqual([task["issue"] for task in report["tasks"]], [2])

    def test_missing_explicit_issue_does_not_hide_valid_issues(self):
        for item in self.github.items:
            item["assignees"] = []
        with patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])):
            code, report = self.invoke("issues", REPOSITORY, "--issue", "1", "--issue", "999", "--issue", "3",
                                       "--skip-assigned", "--skip-linked-prs", "--dry-run")

        self.assertEqual(code, 2, report)
        self.assertEqual(report["issues_seen"], 2)
        self.assertEqual([item["number"] for item in report["repositories"][0]["issues"]], [1, 3])
        self.assertEqual(report["failures"], [{"repository": REPOSITORY, "issue": 999,
                                               "error": "GitHub returned HTTP 404; no retry was made"}])
        self.assertFalse(self.state.exists())

    def test_prepare_and_enqueue_skip_linked_issues_within_the_attempt_limit(self):
        url = f"https://github.com/{REPOSITORY}/pull/19"
        with patch.object(self.github, "issue_pull_request_links", side_effect=[(url, None, []), (None, None, [])]) as lookup:
            code, report = self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--max-tasks", "2",
                                       "--skip-linked-prs")
        self.assertEqual(code, 0, report)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(report["skipped"][0]["issue"], 1)
        self.assertEqual(report["skipped"][0]["pull_request"], url)
        self.assertEqual([task["issue"] for task in report["tasks"]], [2])
        self.assertEqual(report["deferred_issues"], 1)
        self.assertEqual(self.github.snapshots, 1)

    def test_failed_pull_request_lookup_does_not_block_a_retry(self):
        args = ("issues", REPOSITORY, "--issue", "1", "--prepare", "--skip-linked-prs")
        with patch.object(self.github, "issue_pull_request_links", side_effect=GitHubError("lookup failed")):
            code, failed = self.invoke(*args)
        self.assertEqual(code, 2)
        self.assertEqual(failed["tasks"], [])
        self.assertIn("lookup failed", failed["failures"][0]["error"])
        self.assertEqual(self.github.snapshots, 0)
        with patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])):
            code, completed = self.invoke(*args)
        self.assertEqual(code, 0)
        self.assertEqual([task["issue"] for task in completed["tasks"]], [1])

    def test_cached_continuation_advances_past_a_linked_prefix(self):
        with patch.object(self.github, "issue_pull_request_links",
                          side_effect=[(f"https://github.com/{REPOSITORY}/pull/19", None, []), (None, None, [])]) as lookup:
            code, first = self.invoke("issues", REPOSITORY, "--all", "--prepare", "--max-tasks", "1",
                                      "--skip-linked-prs")
            self.assertEqual(code, 0, first)
            self.assertEqual(first["tasks"], [])
            self.assertEqual(first["deferred_issues"], 2)
            self.assertEqual(first["next_command"], first["preparation_resume_command"])
            self.assertIn(f"{REPOSITORY}#1", first["preparation_resume_command"])
            code, second = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "1",
                                       "--skip-linked-prs", "--after-issue", f"{REPOSITORY}#1")
        self.assertEqual(code, 0, second)
        self.assertEqual([task["issue"] for task in second["tasks"]], [2])
        self.assertIn(f"{REPOSITORY}#2", second["preparation_resume_command"])
        self.assertEqual([call.args[1] for call in lookup.call_args_list], [1, 2])

    def test_cached_continuation_preserves_reverse_order_issue_selection(self):
        options = ("--issue", "3", "--issue", "1", "--prepare", "--max-tasks", "1", "--skip-linked-prs")
        with patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])) as lookup:
            code, first = self.invoke("issues", REPOSITORY, *options)
            self.assertEqual(code, 0, first)
            self.assertIn(f"{REPOSITORY}#1", first["preparation_resume_command"])
            code, second = self.invoke("issues", REPOSITORY, *options, "--from-cache", "--after-issue",
                                       f"{REPOSITORY}#1")
        self.assertEqual(code, 0, second)
        self.assertEqual([task["issue"] for task in second["tasks"]], [3])
        self.assertEqual([call.args[1] for call in lookup.call_args_list], [1, 3])

    def test_merged_claim_is_visible_in_dry_run_and_does_not_skip_preparation(self):
        url = f"https://github.com/{REPOSITORY}/pull/19"
        merged = {"state": "MERGED", "url": url, "base_branch": "develop", "merged_at": "2025-04-28T01:39:19Z"}
        args = ("issues", REPOSITORY, "--issue", "1", "--prepare", "--skip-linked-prs", "--dry-run")
        with patch.object(self.github, "issue_pull_request_links", return_value=(None, merged, [])):
            code, report = self.invoke(*args)
            human_code, human = self.invoke(*args, human=True)
        self.assertEqual(code, 0, report)
        self.assertEqual(human_code, 0, human)
        self.assertEqual(report["merged_pull_requests"], [{
            "repository": REPOSITORY, "issue": 1, "pull_request": url,
            "base_branch": "develop", "merged_at": "2025-04-28T01:39:19Z",
        }])
        self.assertEqual([task["issue"] for task in report["tasks"]], [1])
        self.assertEqual(report["skipped"], [])
        self.assertIn(f"{url} merged into develop", human)
        self.assertFalse(self.state.exists())

    def test_standalone_link_screen_lists_verified_issues_without_preparing_tasks(self):
        self.github.items = FixtureGitHub(count=4).items
        url = f"https://github.com/{REPOSITORY}/pull/19"
        merged = {"url": url, "base_branch": "develop", "merged_at": STAMP}
        with patch.object(self.github, "issue_pull_request_links", side_effect=[
            (url, None, []), (None, merged, []), GitHubError("lookup failed")
        ]) as lookup:
            code, report = self.invoke("issues", REPOSITORY, "--all", "--skip-linked-prs",
                                       "--max-tasks", "3", "--dry-run")
        self.assertEqual(code, 2, report)
        self.assertEqual(report["issues_seen"], 4)
        self.assertEqual([issue["number"] for issue in report["repositories"][0]["issues"]], [2])
        self.assertEqual(report["skipped"][0]["pull_request"], url)
        self.assertEqual(report["merged_pull_requests"][0]["issue"], 2)
        self.assertEqual(report["failures"][0]["issue"], 3)
        self.assertEqual(report["deferred_issues"], 1)
        self.assertEqual(lookup.call_count, 3)
        self.assertEqual(report["tasks"], [])
        self.assertEqual((self.github.snapshots, self.github.blobs), (0, 0))
        self.assertFalse(self.state.exists())

    def test_link_screen_reports_repository_publication_hints(self):
        cases = (
            ({"has_pull_requests": False, "pull_request_creation_policy": "all"}, "has_pull_requests: false"),
            ({"has_pull_requests": True, "pull_request_creation_policy": "collaborators_only"}, "collaborators_only"),
        )
        for settings, hint in cases:
            with self.subTest(settings=settings):
                self.github.repository_settings = settings
                with patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])):
                    code, report = self.invoke("issues", REPOSITORY, "--issue", "1",
                                               "--skip-linked-prs", "--dry-run")
                self.assertEqual(code, 0, report)
                scan = report["repositories"][0]
                self.assertEqual([issue["number"] for issue in scan["issues"]], [1])
                self.assertIn(hint, scan["publication_hints"][0])
                self.assertIn(hint, render(report))
        self.assertFalse(self.state.exists())

    def test_link_screen_continues_when_publication_hints_are_unavailable(self):
        metadata = self.github.get(f"/repos/{REPOSITORY}")
        with (
            patch.object(self.github, "_active_public_repo",
                         side_effect=[metadata, GitHubError("repository metadata unavailable")]),
            patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])) as lookup,
        ):
            code, report = self.invoke("issues", REPOSITORY, "--issue", "1",
                                       "--skip-linked-prs", "--dry-run")
        self.assertEqual(code, 0, report)
        lookup.assert_called_once_with(REPOSITORY, 1)
        self.assertEqual([issue["number"] for issue in report["repositories"][0]["issues"]], [1])
        self.assertIn("repository metadata unavailable", render(report))

    def test_visible_pr_reference_is_reported_without_skipping_the_issue(self):
        issue_url = f"https://github.com/{REPOSITORY}/issues/1"
        pr_url = f"https://github.com/{REPOSITORY}/pull/259"
        response = {"data": {"repository": {
            "isPrivate": False, "isArchived": False, "isDisabled": False,
            "issue": {
                "url": issue_url, "bodyHTML": "", "author": None, "comments": {"nodes": []},
                "closedByPullRequestsReferences": {"nodes": []},
                "timelineItems": {
                    "nodes": [{
                        "__typename": "CrossReferencedEvent", "isCrossRepository": False,
                        "source": {
                            "__typename": "PullRequest", "number": 259, "state": "MERGED",
                            "url": pr_url, "title": "Align training data",
                            "bodyHTML": f'<p>Regression test for issue <a href="{issue_url}">#1</a></p>',
                            "baseRefName": "develop", "mergedAt": STAMP,
                            "repository": {"nameWithOwner": REPOSITORY, "isPrivate": False},
                        },
                    }],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            },
        }}}
        args = ("issues", REPOSITORY, "--issue", "1", "--skip-linked-prs", "--dry-run")
        with patch.object(self.github, "_request_json", return_value=response) as request:
            code, inventory = self.invoke(*args)
            self.assertEqual(request.call_count, 1)
            prepared_code, preparation = self.invoke(*args, "--prepare")
            human_code, human = self.invoke(*args, human=True)
        expected = [{"repository": REPOSITORY, "issue": 1, "pull_request": pr_url,
                     "state": "MERGED", "base_branch": "develop", "merged_at": STAMP}]
        for report in (inventory, preparation):
            self.assertEqual(report.get("pull_request_references"), expected)
            self.assertEqual(report["skipped"], [])
            self.assertEqual(report["merged_pull_requests"], [])
        self.assertEqual((code, prepared_code, human_code), (0, 0, 0))
        self.assertEqual([item["number"] for item in inventory["repositories"][0]["issues"]], [1])
        self.assertEqual([task["issue"] for task in preparation["tasks"]], [1])
        self.assertIn("Pull request references for manual review", human)
        self.assertIn(pr_url, human)
        self.assertFalse(self.state.exists())

    def test_reporters_issue_description_reference_does_not_block_preparation(self):
        pr_url = f"https://github.com/{REPOSITORY}/pull/259"
        response = {"data": {"repository": {
            "isPrivate": False, "isArchived": False, "isDisabled": False,
            "issue": {
                "url": f"https://github.com/{REPOSITORY}/issues/1",
                "bodyHTML": f'<p>On <a data-hovercard-type="pull_request" href="{pr_url}">#259</a> the error persists.</p>',
                "author": {"login": "reporter"}, "comments": {"nodes": []},
                "closedByPullRequestsReferences": {"nodes": []},
                "timelineItems": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            },
        }}}
        original_get = self.github.get

        def get(path, params=None):
            if path == f"/repos/{REPOSITORY}/pulls/259":
                return {"number": 259, "html_url": pr_url, "state": "open", "user": {"login": "reporter"},
                        "base": {"repo": {"full_name": REPOSITORY, "private": False}}}
            return original_get(path, params)

        with patch.object(self.github, "_request_json", return_value=response), patch.object(self.github, "get", get):
            code, report = self.invoke("issues", REPOSITORY, "--issue", "1", "--skip-linked-prs",
                                       "--prepare", "--dry-run")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["skipped"], [])
        self.assertEqual([task["issue"] for task in report["tasks"]], [1])
        self.assertEqual(report["pull_request_references"], [
            {"repository": REPOSITORY, "issue": 1, "pull_request": pr_url, "state": "OPEN"},
        ])
        self.assertFalse(self.state.exists())

    def test_open_pr_title_references_are_opt_in_bounded_and_advisory(self):
        for item, number in zip(self.github.items, (31, 32, 310), strict=True):
            item.update(number=number, html_url=f"https://github.com/{REPOSITORY}/issues/{number}")

        def pull_request(number, title):
            return {"__typename": "PullRequest", "number": number, "state": "OPEN",
                    "url": f"https://github.com/{REPOSITORY}/pull/{number}", "title": title,
                    "repository": {"nameWithOwner": REPOSITORY, "isPrivate": False}}

        title_match = pull_request(82, "Allow excluding aggregates (#31) and review #31")
        other_issue = pull_request(83, "Fix other/repository#31 while updating #310")
        visible = pull_request(86, "Discuss #31")
        closing = pull_request(87, "Fix #32")
        requested_issues, title_limits = [], []

        def request(path, *, payload):
            self.assertEqual(path, "/graphql")
            variables = payload["variables"]
            repo = {"isPrivate": False, "isArchived": False, "isDisabled": False}
            if "number" not in variables:
                title_limits.append(variables["limit"])
                repo["pullRequests"] = {"nodes": [title_match, other_issue, visible, closing]}
            else:
                number = variables["number"]
                requested_issues.append(number)
                url = f"https://github.com/{REPOSITORY}/issues/{number}"
                links = []
                if number == 31:
                    links.append({"__typename": "CrossReferencedEvent", "isCrossRepository": False,
                                  "source": {**visible, "bodyHTML": f'<p>Example <a href="{url}">#31</a></p>'}})
                repo["issue"] = {
                    "url": url, "bodyHTML": "", "author": None, "comments": {"nodes": []},
                    "closedByPullRequestsReferences": {"nodes": [closing] if number == 32 else []},
                    "timelineItems": {"nodes": links, "pageInfo": {"hasNextPage": False}},
                }
            return {"data": {"repository": repo}}

        args = ("issues", REPOSITORY, "--all", "--dry-run", "--skip-linked-prs")
        with patch.object(self.github, "_request_json", side_effect=request):
            code, default = self.invoke(*args)
            self.assertEqual(title_limits, [])
            self.assertEqual(requested_issues, [31, 32, 310])
            code_with_advisory, advisory = self.invoke(*args, "--include-pr-title-references")
            self.assertEqual(title_limits, [100])
            human_code, human = self.invoke(*args, "--include-pr-title-references", human=True)
        self.assertEqual((code, code_with_advisory, human_code), (0, 0, 0))
        self.assertEqual([issue["number"] for issue in advisory["repositories"][0]["issues"]], [31, 310])
        self.assertEqual(advisory["skipped"], default["skipped"])
        self.assertEqual(advisory["skipped"][0]["pull_request"], closing["url"])
        self.assertEqual(advisory["pull_request_references"], [
            *default["pull_request_references"],
            {"repository": REPOSITORY, "issue": 31, "state": "OPEN", "pull_request": title_match["url"],
             "source": "title"},
            {"repository": REPOSITORY, "issue": 310, "state": "OPEN", "pull_request": other_issue["url"],
             "source": "title"},
        ])
        self.assertEqual(len(default["pull_request_references"]), 1)
        self.assertNotIn("pull_request_title_coverage", default)
        self.assertIn("up to 100", advisory["pull_request_title_coverage"])
        self.assertIn(advisory["pull_request_title_coverage"], human)
        self.assertIn("open (title mention)", human)
        self.assertIn("--include-pr-title-references", advisory["next_command"])

    def test_pr_title_lookup_failure_keeps_native_screening_and_retries_next_invocation(self):
        args = ("issues", REPOSITORY, "--all", "--skip-linked-prs", "--include-pr-title-references", "--dry-run")
        with (patch.object(self.github, "issue_pull_request_links", return_value=(None, None, [])) as native,
              patch.object(self.github, "open_pull_request_title_references",
                           side_effect=[GitHubError("title lookup failed"), {}]) as titles):
            code, failed = self.invoke(*args)
            self.assertEqual(native.call_count, 3)
            self.assertEqual(titles.call_count, 1)
            retried_code, retried = self.invoke(*args)
        self.assertEqual((code, retried_code), (2, 0))
        self.assertEqual(failed["repositories"], retried["repositories"])
        self.assertEqual(len(failed["failures"]), 1)
        self.assertIn("title lookup failed", failed["failures"][0]["error"])
        self.assertEqual(retried["failures"], [])

    def test_standalone_link_screen_resumes_cached_work_and_refreshes_issue_state(self):
        reference = {"state": "OPEN", "url": f"https://github.com/{REPOSITORY}/pull/28"}
        with (patch.object(self.github, "issue_pull_request_links",
                           side_effect=[(None, None, []), (None, None, [reference])]) as lookup,
              patch.object(self.github, "open_pull_request_title_references", return_value={}) as title_lookup):
            code, first = self.invoke("issues", REPOSITORY, "--all", "--skip-linked-prs",
                                      "--include-pr-title-references", "--max-tasks", "1")
            self.assertEqual(code, 0, first)
            self.assertEqual(first["next_command"], first["link_screen_resume_command"])
            self.assertNotIn("--prepare", first["next_command"])
            self.assertIn("--include-pr-title-references", first["next_command"])
            self.github.items[1]["state"] = "closed"
            code, second = self.invoke("issues", REPOSITORY, "--from-cache", "--skip-linked-prs",
                                       "--include-pr-title-references", "--after-issue", f"{REPOSITORY}#1",
                                       "--max-tasks", "2", "--repo-limit", "21")
        self.assertEqual(code, 0, second)
        self.assertRegex(second["next_command"], r"(?:'--repo-limit'|--repo-limit) (?:'21'|21)(?: |$)")
        self.assertEqual([item["number"] for item in second["repositories"][0]["issues"]], [3])
        self.assertEqual(second["pull_request_references"], [{
            "repository": REPOSITORY, "issue": 3, "state": "OPEN", "pull_request": reference["url"],
        }])
        self.assertEqual(second["skipped"][0]["issue"], 2)
        self.assertEqual([call.args[1] for call in lookup.call_args_list], [1, 3])
        self.assertEqual(title_lookup.call_count, 2)
        self.assertFalse((self.state / "tasks").exists())

    def test_inventory_and_cached_batches_need_no_model_or_configuration(self):
        with patch.object(providers, "complete") as model:
            code, inventory = self.invoke("issues", REPOSITORY, "--all")
            self.assertEqual(code, 0, inventory)
            self.assertEqual(inventory["issues_seen"], 3)
            self.assertTrue(inventory["repositories"][0]["complete"])
            self.assertEqual(self.github.snapshots, 0)
            self.assertEqual(inventory["tasks"], [])
            for expected in ([1, 2], [3]):
                code, batch = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue", "--max-tasks", "2")
                self.assertEqual(code, 0, batch)
                self.assertEqual([item["issue"] for item in batch["tasks"]], expected)
                self.assertTrue(all(Path(item["task"]).is_file() for item in batch["tasks"]))
            self.assertEqual(self.github.pages, [1])
            self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 3)
            self.assertFalse(self.config.exists())
            model.assert_not_called()

    def test_comments_and_source_updates_do_not_create_paid_duplicate_jobs(self):
        _, first = self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--max-tasks", "1")
        original = first["tasks"][0]["task_id"]
        self.github.items[0]["updated_at"] = "2026-11-15T12:00:00Z"
        self.github.items[0]["body"] += " Additional evidence."
        self.github.base_sha = "b" * 40
        _, repeated = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(repeated["tasks"], [])
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 1)
        _, refreshed = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue", "--refresh")
        self.assertNotEqual(refreshed["tasks"][0]["task_id"], original)
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 2)

    def test_prepared_host_task_can_be_enqueued_without_rereading_source(self):
        _, first = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        snapshots = self.github.snapshots
        _, queued = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue")
        self.assertEqual(queued["tasks"][0]["task_id"], first["tasks"][0]["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])
        self.assertEqual(self.github.snapshots, snapshots)

    def test_failed_branch_refresh_does_not_block_previously_prepared_work(self):
        _, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        code, failed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare",
                                   "--base-branch", "missing", "--refresh")
        self.assertEqual(code, 2, failed)
        self.assertIn("HTTP 404", failed["failures"][0]["error"])

        code, queued = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(code, 0, queued)
        self.assertEqual(queued["tasks"][0]["task_id"], default["tasks"][0]["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])

    def test_preparation_failures_only_block_retries_for_the_same_base_branch(self):
        code, failed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--base-branch", "missing")
        self.assertEqual(code, 2, failed)
        _, blocked = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--base-branch", "missing")
        self.assertIn("HTTP 404", blocked["skipped"][0]["previous_error"])
        code, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        self.assertEqual(code, 0, default)
        self.assertEqual(len(default["tasks"]), 1)

        code, failed = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare", "--file", "missing.py")
        self.assertEqual(code, 2, failed)
        code, alternate = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare", "--base-branch", "dev")
        self.assertEqual(code, 0, alternate)
        self.assertEqual(alternate["tasks"][0]["base_branch"], "dev")

    def test_explicit_base_branch_requires_refresh_before_reusing_issue_work(self):
        _, default = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        original = default["tasks"][0]
        catalog_path = self.state / "issues.sqlite3"
        with closing(sqlite3.connect(catalog_path)) as connection, connection:
            connection.execute("DROP TABLE prepared_branches")
            connection.execute("DROP TABLE branch_failures")
        before = catalog_path.read_bytes()

        code, preview = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue",
                                    "--base-branch", "dev", "--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["tasks"], [])
        self.assertIn("different base branch", preview["skipped"][0]["reason"])
        self.assertIn("--base-branch", preview["next_command"])
        self.assertFalse((self.state / "queue.sqlite3").exists())
        self.assertEqual(catalog_path.read_bytes(), before)

        code, refreshed = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare",
                                      "--base-branch", "dev", "--refresh")
        self.assertEqual(code, 0, refreshed)
        switched = refreshed["tasks"][0]
        self.assertEqual(switched["base_branch"], "dev")
        self.assertEqual(self.github.snapshot_branches, [None, "dev"])
        self.assertEqual(switched["base_sha"], original["base_sha"])
        self.assertNotEqual(switched["task_id"], original["task_id"])
        saved = json.loads(Path(switched["task"]).read_text())
        self.assertEqual(saved["base_branch"], "dev")
        validate_task(saved)

        _, legacy = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue")
        self.assertEqual(legacy["tasks"], [])
        self.assertIn("different base branch", legacy["skipped"][0]["reason"])
        snapshots = self.github.snapshots
        _, queued = self.invoke("issues", REPOSITORY, "--issue", "1", "--enqueue", "--base-branch", "dev")
        self.assertEqual(queued["tasks"][0]["task_id"], switched["task_id"])
        self.assertTrue(queued["tasks"][0]["reused"])
        self.assertEqual(self.github.snapshots, snapshots)

    def test_preparation_failures_do_not_starve_later_cached_issues(self):
        self.invoke("issues", REPOSITORY, "--all")
        code, failed = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "2", "--file", "missing.py")
        self.assertEqual(code, 2, failed)
        self.assertEqual([item["issue"] for item in failed["failures"]], [1, 2])
        code, later = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "2")
        self.assertEqual(code, 0, later)
        self.assertEqual([item["issue"] for item in later["tasks"]], [3])
        code, retried = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare", "--refresh")
        self.assertEqual(code, 0, retried)
        self.assertEqual(retried["tasks"][0]["issue"], 1)

    def test_saved_task_mapping_cannot_enqueue_another_issues_snapshot(self):
        _, prepared = self.invoke("issues", REPOSITORY, "--issue", "2", "--prepare")
        self.invoke("issues", REPOSITORY, "--issue", "1")
        catalog = IssueCatalog(self.state / "issues.sqlite3")
        catalog.register(REPOSITORY, 1, prepared["tasks"][0]["task_id"])
        code, rejected = self.invoke("issues", REPOSITORY, "--from-cache", "--issue", "1", "--enqueue")
        self.assertEqual(code, 2, rejected)
        self.assertIn("another repository or issue", rejected["failures"][0]["error"])
        self.assertFalse((self.state / "queue.sqlite3").exists())

    def test_dry_run_never_creates_or_modifies_catalog_tasks_manifest_or_queue(self):
        _, preview = self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--dry-run")
        self.assertEqual(len(preview["tasks"]), 3)
        self.assertNotIn("--from-cache", preview["next_command"])
        self.assertIn("--enqueue", preview["next_command"])
        self.assertNotIn("--dry-run", preview["next_command"])
        self.assertFalse(self.state.exists())
        self.invoke("issues", REPOSITORY, "--all")
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        code, preview = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue", "--dry-run")
        self.assertEqual(code, 0, preview)
        after = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_page_checkpoint_survives_rate_limit_and_resumes_into_the_same_catalog(self):
        self.github = FixtureGitHub(205)
        with patch.object(cli, "GitHubClient", return_value=self.github):
            self.github.fail_page = 2
            code, partial = self.invoke("issues", REPOSITORY, "owner/later", "--all")
            self.assertEqual(code, 2, partial)
            self.assertEqual(partial["issues_seen"], 100)
            self.assertTrue(partial["rate_limited"])
            self.assertEqual(len(partial["failures"]), 1)
            self.assertNotIn("--from-cache", partial["next_command"])
            self.assertIn("--resume", partial["repositories"][0]["resume_command"])
            self.github.fail_page = None
            code, remainder = self.invoke("issues", REPOSITORY, "--all", "--resume")
            self.assertEqual(code, 0, remainder)
            self.assertEqual(remainder["issues_seen"], 105)
            catalog = IssueCatalog(self.state / "issues.sqlite3")
            self.assertEqual(len(list(catalog.records(REPOSITORY, "open", []))), 205)
            self.assertTrue(remainder["repositories"][0]["complete"])

    def test_rate_limit_before_first_page_retries_live_scan_after_reset(self):
        self.github.fail_page = 1
        code, report = self.invoke("issues", REPOSITORY, "owner/later", "--limit", "2", "--newest-first")
        self.assertEqual(code, 2, report)
        self.assertTrue(report["rate_limited"])
        self.assertEqual(self.github.pages, [1])
        self.assertEqual(report["repositories"], [])
        self.assertIn("owner/later", report["next_command"])
        self.assertIn("--limit", report["next_command"])
        self.assertIn("--newest-first", report["next_command"])
        self.assertNotIn("--from-cache", report["next_command"])

    def test_rate_limit_during_cached_link_checks_leaves_failed_issue_eligible(self):
        self.invoke("issues", REPOSITORY, "--all")
        options = ("issues", REPOSITORY, "--from-cache", "--skip-linked-prs", "--after-issue", f"{REPOSITORY}#1")
        error = GitHubRateLimitError("GitHub GraphQL rate limit reached; no retry was made")
        with patch.object(self.github, "issue_pull_request_links", side_effect=error) as lookup:
            code, report = self.invoke(*options)
        self.assertEqual(code, 2, report)
        self.assertTrue(report["rate_limited"])
        lookup.assert_called_once_with(REPOSITORY, 2)
        self.assertEqual(report["failures"][0]["issue"], 2)
        self.assertIn(f"{REPOSITORY}#1", report["next_command"])
        self.assertNotIn(f"{REPOSITORY}#2", report["next_command"])

    def test_rate_limited_task_can_be_prepared_without_refresh(self):
        options = ("issues", REPOSITORY, "--issue", "1", "--prepare")
        error = GitHubRateLimitError("GitHub returned HTTP 429; no retry was made")
        with patch.object(self.github, "snapshot", side_effect=error):
            code, report = self.invoke(*options)
        self.assertEqual(code, 2, report)
        self.assertTrue(report["rate_limited"])
        self.assertEqual(report["tasks"], [])
        catalog = IssueCatalog(self.state / "issues.sqlite3")
        self.assertIsNone(catalog.failure(REPOSITORY, 1))
        code, prepared = self.invoke(*options)
        self.assertEqual(code, 0, prepared)
        self.assertEqual(prepared["tasks"][0]["issue"], 1)

    def test_newest_scan_resumes_its_own_checkpoint(self):
        with patch.object(cli, "GitHubClient", return_value=FixtureGitHub(205)):
            _, oldest = self.invoke("issues", REPOSITORY, "--limit", "2")
            _, newest = self.invoke("issues", REPOSITORY, "--limit", "2", "--newest-first")
            code, newer_remainder = self.invoke("issues", REPOSITORY, "--newest-first", "--all", "--resume")
            self.assertEqual(code, 0, newer_remainder)
            code, older_remainder = self.invoke("issues", REPOSITORY, "--all", "--resume")
            self.assertEqual(code, 0, older_remainder)
        self.assertEqual([issue["number"] for issue in oldest["repositories"][0]["issues"]], [1, 2])
        self.assertEqual([issue["number"] for issue in newest["repositories"][0]["issues"]], [205, 204])
        self.assertIn("--newest-first", newest["repositories"][0]["resume_command"])
        self.assertNotIn("--newest-first", oldest["repositories"][0]["resume_command"])
        self.assertEqual(
            [issue["number"] for issue in newer_remainder["repositories"][0]["issues"]],
            list(range(203, 0, -1)),
        )
        self.assertEqual(
            [issue["number"] for issue in older_remainder["repositories"][0]["issues"]],
            list(range(3, 206)),
        )

    def test_newest_cached_link_screen_keeps_order_in_its_continuation(self):
        options = ("issues", REPOSITORY, "--skip-linked-prs", "--newest-first")
        linked = f"https://github.com/{REPOSITORY}/pull/19"
        with patch.object(self.github, "issue_pull_request_links",
                          side_effect=[(linked, None, []), (None, None, []), (None, None, [])]) as lookup:
            code, first = self.invoke(*options, "--max-tasks", "1")
            self.assertEqual(code, 0, first)
            self.assertEqual(first["skipped"][0]["issue"], 3)
            self.assertIn("--newest-first", first["link_screen_resume_command"])
            self.assertIn(f"{REPOSITORY}#3", first["link_screen_resume_command"])
            code, remaining = self.invoke(*options, "--from-cache", "--after-issue", f"{REPOSITORY}#3")
            self.assertEqual(code, 0, remaining)
        self.assertEqual([call.args[1] for call in lookup.call_args_list], [3, 2, 1])
        self.assertEqual([issue["number"] for issue in remaining["repositories"][0]["issues"]], [2, 1])
        self.assertFalse((self.state / "tasks").exists())

    def test_cached_preparation_rechecks_current_issue_state(self):
        self.invoke("issues", REPOSITORY, "--all")
        self.github.items[0]["state"] = "closed"
        _, batch = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare", "--max-tasks", "1")
        self.assertEqual(batch["tasks"], [])
        self.assertIn("no longer matches", batch["skipped"][0]["reason"])

    def test_inventory_reports_bounded_assignees_and_unknown_metadata(self):
        logins = [f"contributor-{number}" for number in range(12)]
        self.github.items[0]["assignees"] = [{"login": login, "email": "private-field"} for login in logins]
        self.github.items[1]["assignees"] = []
        self.github.items[2]["assignees"] = [{"login": "not\na-login"}]

        code, report = self.invoke("issues", REPOSITORY, "--all")
        self.assertEqual(code, 0, report)
        issues = report["repositories"][0]["issues"]
        self.assertEqual(issues[0]["assignees"], {"logins": logins[:10], "total": 12, "source": "github"})
        self.assertEqual(issues[1]["assignees"], {"logins": [], "total": 0, "source": "github"})
        self.assertIsNone(issues[2]["assignees"])
        self.assertNotIn("private-field", json.dumps(report))

        code, summary = self.invoke("issues", REPOSITORY, "--from-cache", human=True)
        self.assertEqual(code, 0, summary)
        self.assertIn("12 assignees (cached)", summary)
        self.assertIn("unassigned (cached)", summary)
        self.assertIn("assignment unknown", summary)

    def test_cached_preparation_reports_live_assignees_outside_task_payload(self):
        catalog = IssueCatalog(self.state / "issues.sqlite3")
        old_record = self.github.issue(REPOSITORY, 1)
        old_record.pop("assignees", None)
        catalog.save_page(REPOSITORY, [old_record])
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]

        code, report = self.invoke("issues", REPOSITORY, "--from-cache", "--prepare")
        self.assertEqual(code, 0, report)
        self.assertIsNone(report["repositories"][0]["issues"][0]["assignees"])
        prepared = report["tasks"][0]
        self.assertEqual(prepared["assignees"], {"logins": ["current-owner"], "total": 1, "source": "github"})
        self.assertNotIn("assignees", json.loads(Path(prepared["task"]).read_text())["issue"])

        self.github.items[0]["assignees"] = []
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, report = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue")
        self.assertEqual(code, 0, report)
        queued = report["tasks"][0]
        self.assertTrue(queued["reused"])
        self.assertEqual(queued["task_id"], prepared["task_id"])
        self.assertEqual(queued["assignees"], {"logins": ["current-owner"], "total": 1, "source": "cache"})
        live_issue.assert_not_called()

    def test_skip_assigned_uses_live_scan_without_spending_task_slots(self):
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]
        self.github.items[2]["assignees"] = []
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, report = self.invoke("issues", REPOSITORY, "--all", "--enqueue",
                                       "--skip-assigned", "--max-tasks", "1")
        self.assertEqual(code, 0, report)
        self.assertTrue(report["skip_assigned"])
        self.assertEqual([item["issue"] for item in report["skipped"]], [1, 2])
        self.assertEqual(report["skipped"][0]["assignees"]["total"], 1)
        self.assertIsNone(report["skipped"][1]["assignees"])
        self.assertEqual([item["issue"] for item in report["tasks"]], [3])
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 1)
        self.assertEqual(self.github.snapshots, 1)
        live_issue.assert_not_called()

    def test_combined_screening_preserves_both_filters_in_cached_continuation(self):
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]
        self.github.items[1]["assignees"] = []
        self.github.items[2]["assignees"] = []
        url = f"https://github.com/{REPOSITORY}/pull/19"
        options = ("issues", REPOSITORY, "--skip-assigned", "--skip-linked-prs", "--max-tasks", "1")
        with patch.object(self.github, "issue_pull_request_links",
                          side_effect=[(url, None, []), (None, None, [])]) as lookup:
            code, first = self.invoke(*options, "--all")
            self.assertEqual(code, 0, first)
            self.assertEqual([item["issue"] for item in first["skipped"]], [1, 2])
            self.assertEqual(first["skipped"][1]["pull_request"], url)
            self.assertEqual(first["deferred_issues"], 1)
            resume = first["link_screen_resume_command"]
            self.assertIn("--skip-assigned", resume)
            self.assertIn("--skip-linked-prs", resume)
            self.assertIn(f"{REPOSITORY}#2", resume)
            code, second = self.invoke(*options, "--from-cache", "--after-issue", f"{REPOSITORY}#2")
        self.assertEqual(code, 0, second)
        self.assertEqual([call.args[1] for call in lookup.call_args_list], [2, 3])
        self.assertEqual([item["number"] for item in second["repositories"][0]["issues"]], [3])
        self.assertEqual(second["repositories"][0]["issues"][0]["assignees"]["source"], "github")
        self.assertEqual(second["tasks"], [])
        self.assertEqual(self.github.snapshots, 0)

    def test_skip_assigned_rechecks_cached_state_and_assignment_before_reuse(self):
        self.github.items[0]["assignees"] = []
        self.github.items[1]["assignees"] = [{"login": "previous-owner"}]
        self.github.items[2]["assignees"] = []
        _, initial = self.invoke("issues", REPOSITORY, "--all", "--prepare")
        saved_task = initial["tasks"][1]["task_id"]
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]
        self.github.items[1]["assignees"] = []
        self.github.items[2]["state"] = "closed"
        snapshots = self.github.snapshots
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, report = self.invoke("issues", REPOSITORY, "--from-cache", "--enqueue",
                                       "--skip-assigned", "--max-tasks", "2")
        self.assertEqual(code, 0, report)
        self.assertEqual([call.args[1] for call in live_issue.call_args_list], [1, 2, 3])
        self.assertEqual([item["issue"] for item in report["skipped"]], [1, 3])
        task, = report["tasks"]
        self.assertEqual(task["task_id"], saved_task)
        self.assertTrue(task["reused"])
        self.assertEqual(task["assignees"], {"logins": [], "total": 0, "source": "github"})
        self.assertEqual(TaskQueue(self.state / "queue.sqlite3").counts()["queued"], 1)
        self.assertEqual(self.github.snapshots, snapshots)

    def test_assignment_lookup_failure_does_not_use_or_poison_prepared_task(self):
        self.github.items[0]["assignees"] = []
        _, initial = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        task_id = initial["tasks"][0]["task_id"]
        command = ("issues", REPOSITORY, "--issue", "1", "--from-cache", "--enqueue", "--skip-assigned")
        with patch.object(self.github, "issue", side_effect=GitHubError("GitHub issue read failed")) as live_issue:
            with patch.object(cli, "_read_task") as read_task:
                code, failed = self.invoke(*command)
            read_task.assert_not_called()
        self.assertEqual(code, 2, failed)
        self.assertEqual(failed["tasks"], [])
        self.assertIn("GitHub issue read failed", failed["failures"][0]["error"])
        live_issue.assert_called_once_with(REPOSITORY, 1)
        self.assertFalse((self.state / "queue.sqlite3").exists())
        catalog = IssueCatalog(self.state / "issues.sqlite3")
        self.assertIsNone(catalog.failure(REPOSITORY, 1))
        self.assertEqual(catalog.prepared(REPOSITORY, 1), {"task_id": task_id, "enqueued": False})
        code, retried = self.invoke(*command)
        self.assertEqual(code, 0, retried)
        self.assertTrue(retried["tasks"][0]["reused"])
        self.assertEqual(retried["tasks"][0]["task_id"], task_id)

    def test_skip_assigned_cached_continuation_after_lookup_budget(self):
        self.github.items = FixtureGitHub(7).items
        for item in self.github.items[0:5:2]:
            item["assignees"] = [{"login": "current-owner"}]
        self.github.items[5]["assignees"] = []
        self.github.items[6]["labels"] = [{"name": "feature"}]
        self.invoke("issues", REPOSITORY, "--all")
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, preview = self.invoke("issues", REPOSITORY, "--from-cache", "--label", "bug",
                                        "--prepare", "--skip-assigned", "--max-tasks", "1",
                                        "--file", "src/average.py", "--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual([call.args[1] for call in live_issue.call_args_list], [1, 2, 3, 4, 5])
        self.assertEqual(preview["tasks"], [])
        self.assertEqual(preview["deferred_issues"], 1)
        self.assertEqual(self.github.snapshots, 0)
        after = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        checks = preview["assignment_checks"]
        self.assertEqual(checks["made"], checks["limit"])
        continuation, = checks["continuations"]
        self.assertEqual(continuation["issues"], [6])
        self.assertEqual(preview["next_command"], continuation["command"])
        summary = render(preview)
        self.assertIn("Cached assignment checks: 5 of 5", summary)
        self.assertIn("Deferred by the cached assignment check limit: 1", summary)
        self.assertIn(continuation["command"], summary)
        arguments = shlex.split(preview["next_command"])[3:]
        for pair in (("--label", "bug"), ("--file", "src/average.py"), ("--max-tasks", "1")):
            index = arguments.index(pair[0])
            self.assertEqual(arguments[index + 1], pair[1])
        self.assertIn("--skip-assigned", arguments)
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, resumed = self.invoke(*arguments)
        self.assertEqual(code, 0, resumed)
        self.assertEqual([call.args[1] for call in live_issue.call_args_list], [6])
        self.assertEqual([item["issue"] for item in resumed["tasks"]], [6])
        self.assertEqual(self.github.snapshots, 1)

    def test_skip_assigned_live_resume_retains_preparation_options(self):
        self.github.items = FixtureGitHub(101).items
        self.github.items[-1]["assignees"] = []
        code, first = self.invoke("issues", REPOSITORY, "--all", "--max-pages", "1", "--label", "bug",
                                  "--prepare", "--skip-assigned", "--max-tasks", "1", "--comments", "0",
                                  "--file", "src/average.py")
        self.assertEqual(code, 0, first)
        self.assertEqual(first["tasks"], [])
        resume = shlex.split(first["repositories"][0]["resume_command"])[3:]
        self.assertIn("--skip-assigned", resume)
        self.assertIn("--prepare", resume)
        self.assertEqual(resume[resume.index("--max-tasks") + 1], "1")
        code, resumed = self.invoke(*resume)
        self.assertEqual(code, 0, resumed)
        self.assertEqual([item["issue"] for item in resumed["tasks"]], [101])
        self.assertEqual(resumed["tasks"][0]["files"][0], "src/average.py")

    def test_explicit_base_branch_survives_live_resume_with_or_without_assignment_screening(self):
        self.github.items = FixtureGitHub(101).items
        for item in self.github.items:
            item["assignees"] = []
        for screening in (False, True):
            with self.subTest(screening=screening):
                self.state = self.root / f"branch-state-{screening}"
                flags = ["--skip-assigned"] if screening else []
                code, first = self.invoke(
                    "issues", REPOSITORY, "--all", "--max-pages", "1", "--max-tasks", "1",
                    "--prepare", "--base-branch", "dev", *flags,
                )
                self.assertEqual(code, 0, first)
                self.assertEqual(first["tasks"][0]["base_branch"], "dev")
                resume = shlex.split(first["repositories"][0]["resume_command"])[3:]
                self.assertEqual("--skip-assigned" in resume, screening)
                self.assertEqual(resume[resume.index("--base-branch") + 1], "dev")
                code, resumed = self.invoke(*resume)
                self.assertEqual(code, 0, resumed)
                self.assertEqual(
                    [(item["issue"], item["base_branch"]) for item in resumed["tasks"]],
                    [(101, "dev")],
                )

    def test_skip_assigned_filters_live_inventory_without_preparing_work(self):
        self.github.items = FixtureGitHub(4).items
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]
        for item in self.github.items[2:]:
            item["assignees"] = []
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, report = self.invoke("issues", REPOSITORY, "--skip-assigned",
                                       "--max-tasks", "1", "--dry-run")
        self.assertEqual(code, 0, report)
        live_issue.assert_not_called()
        scan, = report["repositories"]
        self.assertEqual([issue["number"] for issue in scan["issues"]], [3, 4])
        self.assertEqual([item["reason"] for item in report["skipped"]],
                         ["Issue is assigned", "Issue assignment is unknown"])
        self.assertEqual(report["deferred_issues"], 0)
        self.assertEqual(report["tasks"], [])
        self.assertEqual(self.github.snapshots, 0)
        self.assertFalse(self.state.exists())

    def test_skip_assigned_cached_inventory_rechecks_and_suggests_an_inventory_continuation(self):
        self.github.items = FixtureGitHub(6).items
        for item in self.github.items:
            item["assignees"] = []
        self.invoke("issues", REPOSITORY, "--all")
        self.github.items[0]["assignees"] = [{"login": "current-owner"}]
        self.github.items[1]["state"] = "closed"
        command = ("issues", REPOSITORY, "--from-cache", "--skip-assigned", "--max-tasks", "1")
        with patch.object(self.github, "issue", wraps=self.github.issue) as live_issue:
            code, report = self.invoke(*command, "--dry-run")
        self.assertEqual(code, 0, report)
        self.assertEqual([call.args[1] for call in live_issue.call_args_list], [1, 2, 3, 4, 5])
        self.assertEqual([issue["number"] for issue in report["repositories"][0]["issues"]], [3, 4, 5])
        self.assertEqual([item["issue"] for item in report["skipped"]], [1, 2])
        self.assertEqual(report["deferred_issues"], 1)
        arguments = shlex.split(report["next_command"])[3:]
        self.assertIn("--skip-assigned", arguments)
        self.assertNotIn("--prepare", arguments)
        self.assertNotIn("--enqueue", arguments)
        code, resumed = self.invoke(*arguments)
        self.assertEqual(code, 0, resumed)
        self.assertEqual([issue["number"] for issue in resumed["repositories"][0]["issues"]], [6])
        self.assertEqual(self.github.snapshots, 0)

    def test_assignment_inventory_next_command_preserves_the_repository_limit(self):
        code, report = self.invoke("issues", REPOSITORY, "--skip-assigned", "--repo-limit", "30")
        self.assertEqual(code, 0, report)
        arguments = shlex.split(report["next_command"])[3:]
        self.assertEqual(arguments[arguments.index("--repo-limit") + 1], "30")
        self.assertNotIn("--prepare", arguments)

    def test_new_comments_between_scan_and_preparation_keep_valid_coverage(self):
        self.github.items[0]["comments"] = 1
        comments = [{"url": f"https://github.com/{REPOSITORY}/issues/1#issuecomment-{number}",
                     "body": "New evidence", "updated_at": STAMP, "body_truncated": False} for number in (10, 11)]
        with patch.object(self.github, "issue_comments", return_value={"comments": comments, "comments_total": 2, "complete": True}):
            code, prepared = self.invoke("issues", REPOSITORY, "--issue", "1", "--prepare")
        self.assertEqual(code, 0, prepared)
        task = json.loads(Path(prepared["tasks"][0]["task"]).read_text())
        self.assertEqual(task["issue"]["comments_total"], 2)
        self.assertTrue(task["issue"]["comments_complete"])
        validate_task(task)

    def test_issue_proposal_worker_respects_weekly_job_cap_and_preserves_provenance(self):
        self.invoke("issues", REPOSITORY, "--all", "--enqueue", "--max-tasks", "2")
        self.invoke("init", "--provider", "ollama", "--model", "synthetic-model", "--weekly-jobs", "1")
        proposal = json.dumps({"summary": "Preserve a fractional mean.",
            "unified_diff": "diff --git a/src/average.py b/src/average.py\n--- a/src/average.py\n+++ b/src/average.py\n@@ -1,2 +1,2 @@\n def mean(values):\n-    return sum(values) // len(values)\n+    return sum(values) / len(values)\n",
            "validation_commands": ["python -m unittest"], "risks": []})
        with patch.object(cli, "diagnose", return_value={"ready_for_inference": True, "checks": []}), \
             patch.object(providers, "complete", return_value=providers.ProviderResult(proposal, 40, 10)) as model:
            _, worked = self.invoke("worker", "--max-jobs", "2")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(worked["counts"]["completed"], 1)
        self.assertEqual(worked["counts"]["blocked"], 1)
        report = json.loads(Path(worked["results"][0]["report"]).read_text())
        self.assertEqual(report["issue"]["url"], f"https://github.com/{REPOSITORY}/issues/1")
        self.assertEqual(report["diff_check"]["status"], "matches_snapshot")
        self.assertEqual(report["tests"], "not_run")
        self.assertEqual(report["publication"], "local_only")
        task = TaskQueue(self.state / "queue.sqlite3").get(report["task_id"])["task"]
        validate_task(task)
        self.assertIn('"issue"', model.call_args.args[1])
        self.assertEqual(self.github.snapshots, 1)
        self.assertEqual(self.github.blobs, len(task["files"]))

    def test_human_output_is_useful_and_invalid_limits_do_not_write(self):
        _, preview = self.invoke("issues", REPOSITORY, "--all", "--dry-run", human=True)
        self.assertIn("Zero model calls", preview)
        self.assertIn("owner/example: 3 issue(s)", preview)
        self.assertNotIn("truncates the mean", preview)
        code, error = self.invoke("issues", REPOSITORY, "--max-tasks", "0")
        self.assertEqual(code, 2)
        self.assertIn("--max-tasks", error["error"])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
