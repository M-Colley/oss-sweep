import base64
from datetime import date
import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from oss_sweep.github import (
    DesignAgreementError,
    GitHubAccessError,
    GitHubClient,
    GitHubError,
    GitHubRateLimitError,
    _NoRedirect,
)


def repository(name, **overrides):
    result = {"full_name": f"owner/{name}", "html_url": f"https://github.com/owner/{name}",
              "private": False, "archived": False, "disabled": False, "fork": False,
              "stargazers_count": 12, "license": {"spdx_id": "MIT"}}
    result.update(overrides)
    return result


def star(name, starred_at, **overrides):
    return {"starred_at": starred_at, "repo": repository(name, **overrides)}


def pull(number, author, created_at, **metadata):
    return {"number": number, "user": {"login": author}, "created_at": created_at, **metadata}


class FakeResponse(io.BytesIO):
    status = 200


class GitHubTests(unittest.TestCase):
    def test_design_agreement_requires_another_maintainers_issue_or_comment(self):
        url = "https://github.com/owner/project/issues/7#issuecomment-99"
        issue = "https://github.com/owner/project/issues/7"

        def item(**overrides):
            return {"html_url": url, "user": {"login": "maintainer", "type": "User"},
                    "author_association": "MEMBER", **overrides}

        client = GitHubClient()
        client.get = Mock(return_value=item())
        self.assertEqual(client.design_agreement("owner/project", 7, url, "publisher"),
                         {"url": url, "author": "maintainer", "association": "MEMBER"})
        client.get.assert_called_once_with("/repos/owner/project/issues/comments/99")
        client.get = Mock(return_value=item(html_url=issue, author_association="OWNER"))
        self.assertEqual(client.design_agreement("owner/project", 7, issue, "publisher")["association"], "OWNER")
        client.get.assert_called_once_with("/repos/owner/project/issues/7")
        for overrides, publisher in (({"author_association": "CONTRIBUTOR"}, "publisher"),
                                     ({"author_association": None}, "publisher"),
                                     ({"user": {"login": "helper[bot]", "type": "Bot"}}, "publisher"),
                                     ({"html_url": "https://github.com/owner/project/pull/7#issuecomment-99"}, "publisher"),
                                     ({}, "Maintainer")):
            with self.subTest(overrides=overrides, publisher=publisher):
                client.get = Mock(return_value=item(**overrides))
                with self.assertRaises(DesignAgreementError):
                    client.design_agreement("owner/project", 7, url, publisher)
        client.get = Mock()
        for link in ("https://github.com/owner/project/issues/8#issuecomment-99",
                     "https://github.com/owner/other/issues/7", "owner/project#7", None):
            with self.subTest(link=link), self.assertRaises(DesignAgreementError):
                client.design_agreement("owner/project", 7, link, "publisher")
        client.get.assert_not_called()

    def test_viewer_login_requires_a_token_before_any_request(self):
        client = GitHubClient()
        client.get = Mock(return_value={"login": "publisher"})
        with patch.dict("os.environ", {}, clear=True), self.assertRaises(GitHubError):
            client.viewer_login()
        client.get.assert_not_called()
        with patch.dict("os.environ", {"GH_TOKEN": "token"}, clear=True):
            self.assertEqual(client.viewer_login(), "publisher")
        client.get.assert_called_once_with("/user")

    def test_pull_request_count_includes_closed_and_draft_prs_on_the_utc_date(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        client._request_json = Mock(side_effect=[
            ([pull(5, "other-user", "2026-12-11T20:00:00Z"),
              pull(4, "Test-User", "2026-12-11T19:00:00Z", state="closed")],
             '<https://api.github.com/repositories/123/pulls?page=2>; rel="next"'),
            ([pull(3, "TEST-USER", "2026-12-11T00:00:00Z", state="open", draft=True),
              pull(2, "test-user", "2026-12-10T23:59:59Z", state="closed")], None),
        ])
        count = client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))
        self.assertEqual(count, 2)
        self.assertEqual([call.args for call in client._request_json.call_args_list], [
            ("/repos/owner/project/pulls", {"state": "all", "sort": "created", "direction": "desc",
                                           "per_page": 50, "page": page})
            for page in (1, 2)
        ])
        self.assertTrue(all(call.kwargs == {"with_link": True} for call in client._request_json.call_args_list))

    def test_pull_request_count_since_verifies_the_inclusive_window_across_pages(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        pages = [
            [pull(8, "test-user", "2026-12-11T20:00:01Z"),
             pull(7, "Test-User", "2026-12-11T20:00:00Z", state="closed", merged_at="2026-12-11T20:00:00Z"),
             pull(6, "other-user", "2026-12-11T17:00:00Z")],
            [pull(5, "test-user", "2026-12-06T00:00:00Z", state="open", draft=True),
             pull(4, "test-user", "2026-12-04T18:07:10Z", state="closed"),
             pull(3, "test-user", "2026-12-04T18:07:09Z", state="closed")],
        ]
        responses = []
        for next_page, items in enumerate(pages, 2):
            response = FakeResponse(json.dumps(items).encode("utf-8"))
            response.headers = {"Link": f'<https://api.github.com/repositories/123/pulls?page={next_page}>; rel="next"'}
            responses.append(response)
        client._opener.open = Mock(side_effect=responses)
        count = client.count_pull_requests_since("owner/project", "test-user",
                                                 "2026-12-04T18:07:10Z", "2026-12-11T20:00:00Z")
        self.assertEqual(count, 3)
        self.assertEqual(client._opener.open.call_count, 2)

    def test_pull_request_count_reads_pagination_header_from_http_response(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        first_page = FakeResponse(b"[]")
        first_page.headers = {"Link": '<https://api.github.com/pulls?page=2>; rel="next", '
                                      '<https://api.github.com/pulls?page=2>; rel="last"'}
        next_page = FakeResponse(json.dumps([pull(5, "test-user", "2026-12-11T20:00:00Z")]).encode("utf-8"))
        next_page.headers = {"Link": '<https://api.github.com/pulls?page=1>; rel="prev", '
                                     '<https://api.github.com/pulls?page=1>; rel="first"'}
        client._opener.open = Mock(side_effect=[first_page, next_page])
        count = client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))
        self.assertEqual(count, 1)
        requests = [call.args[0].full_url for call in client._opener.open.call_args_list]
        self.assertTrue(requests[1].startswith("https://api.github.com/repos/owner/project/pulls?"))
        self.assertTrue(requests[1].endswith("&page=2"))

    def test_pull_request_count_refuses_incomplete_or_changed_listing(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        entry = pull(5, "other-user", "2026-12-11T20:00:00Z")
        client._request_json = Mock(return_value=([entry], '<https://api.github.com/pulls?page=2>; rel="next"'))
        with patch("oss_sweep.github.MAX_PULL_REQUEST_PAGES", 1):
            with self.assertRaisesRegex(GitHubError, "page limit"):
                client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))
        with self.assertRaisesRegex(GitHubError, "changed during pagination"):
            client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))

    def test_pull_request_count_checks_sort_order_after_crossing_the_cutoff(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        client._request_json = Mock(return_value=([
            pull(5, "test-user", "2026-12-11T20:00:00Z"),
            pull(4, "test-user", "2026-12-10T23:59:59Z"),
            pull(3, "test-user", "2026-12-11T00:00:00Z"),
        ], None))

        with self.assertRaisesRegex(GitHubError, "changed during pagination"):
            client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))

    def test_pull_request_count_rejects_a_partially_valid_pagination_header(self):
        client = GitHubClient()
        client.get = Mock(return_value=repository("project"))
        prev = '<https://api.github.com/pulls?page=1>; rel="prev"'
        for header in (f'{prev}, <unterminated; rel="next"', f'{prev}, {prev}'):
            client._request_json = Mock(return_value=([pull(5, "test-user", "2026-12-11T20:00:00Z")], header))
            with self.subTest(header=header), self.assertRaisesRegex(GitHubError, "Malformed GitHub pagination"):
                client.count_pull_requests("owner/project", "test-user", date(2026, 12, 11))

    def test_discovery_paginates_past_filtered_repositories(self):
        client = GitHubClient()
        first_page = [repository(f"fork-{i}", fork=True) for i in range(97)]
        first_page += [repository("a"), repository("b"), repository("disabled", disabled=True)]
        client.get = Mock(side_effect=[
            {"total_count": 101, "incomplete_results": True, "items": first_page},
            {"total_count": 101, "items": [repository("c")]},
        ])
        result = client.discover("language:Python", limit=3)
        self.assertEqual([item["repository"] for item in result["repositories"]], ["owner/a", "owner/b", "owner/c"])
        self.assertTrue(result["incomplete_results"])
        self.assertEqual(result["total_matches"], 101)
        self.assertEqual([call.args[1]["page"] for call in client.get.call_args_list], [1, 2])
        self.assertTrue(all(call.args[1]["per_page"] == 100 for call in client.get.call_args_list))
        self.assertIn("not a complete", result["coverage"])

    def test_discovery_never_requests_beyond_search_cap(self):
        client = GitHubClient()
        client.get = Mock(return_value={"total_count": 15000, "items": [repository(f"fork-{i}", fork=True) for i in range(100)]})
        result = client.discover("language:Python", limit=3)
        self.assertEqual(result["returned"], 0)
        self.assertEqual(result["search_cap"], 1000)
        self.assertEqual(client.get.call_count, 10)

    def test_discovery_deduplicates_same_repository_across_pages(self):
        client = GitHubClient()
        client.get = Mock(side_effect=[
            {"total_count": 102, "items": [repository("one")] + [repository(f"fork-{i}", fork=True) for i in range(99)]},
            {"total_count": 102, "items": [repository("ONE"), repository("two")]},
        ])
        result = client.discover("python", limit=3)
        self.assertEqual([item["repository"] for item in result["repositories"]], ["owner/one", "owner/two"])

    def test_discovery_rejects_unbounded_or_invalid_input_without_requests(self):
        client = GitHubClient()
        client.get = Mock()
        for query, limit in [("", 10), ("x" * 257, 10), ("python", 1001), ("python", True), ("python", 0)]:
            with self.subTest(query_length=len(query), limit=limit), self.assertRaises(ValueError):
                client.discover(query, limit)
        client.get.assert_not_called()

    def test_starred_discovers_unique_public_candidates_across_pages(self):
        client = GitHubClient()
        first_page = [repository("one")] + [repository(f"fork-{i}", fork=True) for i in range(99)]
        client.get_list = Mock(side_effect=[
            first_page,
            [repository("ONE"), repository("private", private=True), repository("archived", archived=True),
             repository("disabled", disabled=True), repository("two")],
        ])

        result = client.starred("M-Colley", limit=3)

        self.assertEqual([item["repository"] for item in result["repositories"]], ["owner/one", "owner/two"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["scanned_results"], 105)
        self.assertEqual([call.args for call in client.get_list.call_args_list], [
            ("/users/M-Colley/starred", {"sort": "created", "direction": "desc", "per_page": 100, "page": page})
            for page in (1, 2)
        ])

    def test_starred_reports_a_truncated_result_and_rejects_invalid_username(self):
        client = GitHubClient()
        client.get_list = Mock(return_value=[repository("one"), repository("two")])

        with self.assertRaises(ValueError):
            client.starred("../user")
        client.get_list.assert_not_called()

        result = client.starred("octocat", limit=1)
        self.assertEqual(result["returned"], 1)
        self.assertFalse(result["complete"])
        self.assertIn("result limit", result["coverage"])
        self.assertEqual(result["next_cursor"], {"page": 1, "offset": 1})

        resumed = client.starred("octocat", limit=1, start_page=1, start_offset=1)
        self.assertEqual([item["repository"] for item in resumed["repositories"]], ["owner/two"])
        self.assertTrue(resumed["complete"])

    def test_starred_since_returns_new_stars_oldest_first_until_the_window_start(self):
        client = GitHubClient()
        client.get_list = Mock(return_value=[
            star("newest", "2026-12-20T10:00:00Z"), star("fork", "2026-12-19T10:00:00Z", fork=True),
            star("tie-new", "2026-12-14T09:00:00Z"), star("tie-seen", "2026-12-14T09:00:00Z"),
            star("old", "2026-12-13T08:00:00Z"), star("older", "2026-12-01T08:00:00Z"),
        ])

        result = client.starred_since("M-Colley", "2026-12-14T09:00:00Z", seen=["Owner/Tie-Seen"])

        self.assertEqual([(item["repository"], item["starred_at"]) for item in result["repositories"]],
                         [("owner/tie-new", "2026-12-14T09:00:00Z"), ("owner/newest", "2026-12-20T10:00:00Z")])
        self.assertTrue(result["complete"])
        self.assertEqual(result["scanned_results"], 4)
        self.assertEqual(result["next_window"], {"start": "2026-12-20T10:00:00Z", "seen": ["owner/newest"]})
        client.get_list.assert_called_once_with(
            "/users/M-Colley/starred", {"sort": "created", "direction": "desc", "per_page": 100, "page": 1},
            accept="application/vnd.github.star+json")

    def test_starred_since_continues_after_a_limit_inside_one_second(self):
        client = GitHubClient()
        client.get_list = Mock(return_value=[star("c", "2026-12-20T10:00:00Z"), star("b", "2026-12-18T10:00:00Z"),
                                             star("a", "2026-12-18T10:00:00Z")])

        first = client.starred_since("octocat", "2026-12-14T00:00:00Z", limit=1)
        later = client.starred_since("octocat", limit=5, **first["next_window"])

        self.assertEqual([item["repository"] for item in first["repositories"]], ["owner/a"])
        self.assertEqual((first["remaining"], first["complete"]), (2, False))
        self.assertEqual(first["next_window"], {"start": "2026-12-18T10:00:00Z", "seen": ["owner/a"]})
        self.assertEqual([item["repository"] for item in later["repositories"]], ["owner/b", "owner/c"])
        self.assertEqual(later["next_window"], {"start": "2026-12-20T10:00:00Z", "seen": ["owner/c"]})

    def test_starred_since_rejects_bad_input_reordered_listings_and_oversized_windows(self):
        client = GitHubClient()
        client.get_list = Mock()
        for login, start in (("../user", "2026-12-14T00:00:00Z"), ("octocat", "2026-12-14"),
                             ("octocat", "2026-02-30T00:00:00Z")):
            with self.subTest(login=login, start=start), self.assertRaises(ValueError):
                client.starred_since(login, start)
        client.get_list.assert_not_called()

        client.get_list.return_value = [star("a", "2026-12-15T00:00:00Z"), star("b", "2026-12-16T00:00:00Z")]
        with self.assertRaisesRegex(GitHubError, "changed during pagination"):
            client.starred_since("octocat", "2026-12-14T00:00:00Z")

        client.get_list.reset_mock()
        client.get_list.return_value = [star("same", "2026-12-20T00:00:00Z")] * 100
        with self.assertRaisesRegex(ValueError, "More than 2000 stars"):
            client.starred_since("octocat", "2026-12-14T00:00:00Z")
        self.assertEqual(client.get_list.call_count, 20)

    def test_snapshot_resolves_branch_once_then_uses_immutable_tree_sha(self):
        client = GitHubClient()
        client.get = Mock(side_effect=[
            {"default_branch": "release/next", "private": False},
            {"sha": "a" * 40, "commit": {"tree": {"sha": "b" * 40}}},
            {"tree": [], "truncated": True},
        ])
        metadata, commit, tree = client.snapshot("owner/example")
        self.assertEqual(commit, "a" * 40)
        self.assertTrue(tree["truncated"])
        self.assertEqual(client.get.call_args_list[1].args[0], "/repos/owner/example/commits/release%2Fnext")
        self.assertEqual(client.get.call_args_list[2].args[0], "/repos/owner/example/git/trees/" + "b" * 40)

    def test_snapshot_rejects_inactive_private_and_mutable_commit_ids(self):
        client = GitHubClient()
        for metadata in [{"private": True}, {"archived": True}, {"disabled": True}, {}]:
            client.get = Mock(return_value=metadata)
            with self.subTest(metadata=metadata), self.assertRaises(GitHubError):
                client.snapshot("owner/example")
            client.get.assert_called_once()
        client.get = Mock(side_effect=[{"default_branch": "main"}, {"sha": "main"}])
        with self.assertRaises(GitHubError):
            client.snapshot("owner/example")

    def test_explicit_base_branch_uses_branch_lookup_and_pins_returned_tree(self):
        client = GitHubClient()
        head = {"sha": "a" * 40, "commit": {"tree": {"sha": "b" * 40}}}
        client.get = Mock(side_effect=[
            {"default_branch": "main"},
            {"name": "release/next", "commit": head},
            {"tree": [], "truncated": False},
        ])
        metadata, commit, tree = client.snapshot("owner/example", base_branch="release/next")
        self.assertEqual(commit, head["sha"])
        self.assertEqual(client.get.call_args_list[1].args[0], "/repos/owner/example/branches/release%2Fnext")
        self.assertEqual(client.get.call_args_list[2].args[0], "/repos/owner/example/git/trees/" + "b" * 40)

    def test_blob_rejects_binary_oversized_invalid_utf8_and_bad_base64(self):
        client = GitHubClient()
        for raw in [b"x\0y", b"\xff", b"x" * 11]:
            client.get = Mock(return_value={"encoding": "base64", "content": base64.b64encode(raw).decode()})
            with self.subTest(raw=raw), self.assertRaises(GitHubError):
                client.blob("owner/example", "a" * 40, 10)
        client.get = Mock(return_value={"encoding": "base64", "content": "not base64!"})
        with self.assertRaises(GitHubError):
            client.blob("owner/example", "a" * 40, 10)
        client.get = Mock(return_value={"encoding": "base64", "content": base64.b64encode("é\n".encode()).decode()})
        self.assertEqual(client.blob("owner/example", "a" * 40, 10), "é\n")

    def test_redirects_are_not_followed(self):
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, "secret", {}, "https://evil.test"))

    def test_issue_inventory_guides_users_when_a_repository_has_moved(self):
        client = GitHubClient()
        client._opener = Mock()
        client._opener.open.side_effect = HTTPError(
            "https://api.github.com/repos/owner/old-name",
            301, "Moved Permanently", {"Location": "https://api.github.com/repositories/123"}, None,
        )
        with self.assertRaisesRegex(GitHubError, "Use the repository's current owner/name on GitHub"):
            client.issues("owner/old-name")
        client._opener.open.assert_called_once()

    def test_transport_authenticates_with_the_first_nonempty_token(self):
        cases = [
            ({}, None),
            ({"GITHUB_TOKEN": "", "GH_TOKEN": ""}, None),
            ({"GITHUB_TOKEN": "primary-token"}, "Bearer primary-token"),
            ({"GH_TOKEN": "cli-token"}, "Bearer cli-token"),
            ({"GITHUB_TOKEN": "", "GH_TOKEN": "cli-token"}, "Bearer cli-token"),
            ({"GITHUB_TOKEN": "primary-token", "GH_TOKEN": "ignored token"}, "Bearer primary-token"),
        ]
        for environment, authorization in cases:
            with (
                self.subTest(variables=tuple(environment)),
                patch.dict("os.environ", environment, clear=True),
                patch("oss_sweep.github.build_opener") as build_opener,
            ):
                client = GitHubClient()
                build_opener.return_value.open.return_value = FakeResponse(b"{}")

                self.assertEqual(client.get("/search/repositories"), {})

                request = build_opener.return_value.open.call_args.args[0]
                self.assertEqual(request.get_header("Authorization"), authorization)

    def test_transport_rejects_the_selected_invalid_token_without_a_request(self):
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            environment = {"GH_TOKEN": "cli-token", name: "invalid-token\n"}
            with (
                self.subTest(name=name),
                patch.dict("os.environ", environment, clear=True),
                patch("oss_sweep.github.build_opener") as build_opener,
            ):
                client = GitHubClient()
                build_opener.return_value.open.return_value = FakeResponse(b"{}")

                with self.assertRaises(GitHubError) as caught:
                    client.get("/search/repositories")

                self.assertEqual(str(caught.exception), f"{name} contains invalid characters")
                build_opener.return_value.open.assert_not_called()

    def test_transport_redacts_credential_urls_and_raw_error_messages(self):
        with patch.dict("os.environ", {"GITHUB_TOKEN": "secret-github-key"}, clear=True):
            client = GitHubClient()
            for error in [HTTPError("https://secret-github-key.example", 403, "secret-github-key", {}, None), URLError("secret-github-key")]:
                client._opener = Mock()
                client._opener.open.side_effect = error
                with self.subTest(error_type=type(error).__name__), self.assertRaises(GitHubError) as caught:
                    client.get("/search/repositories", {"q": "python"})
                self.assertNotIn("secret-github-key", str(caught.exception))
                request = client._opener.open.call_args.args[0]
                self.assertTrue(request.full_url.startswith("https://api.github.com/"))
                self.assertEqual(request.get_header("Authorization"), "Bearer secret-github-key")
                client._opener.open.assert_called_once()

    def test_transport_preserves_numeric_backoff_hints_only(self):
        client = GitHubClient()
        client._opener = Mock()
        headers = {"Retry-After": "30", "X-RateLimit-Reset": "1234567890"}
        client._opener.open.side_effect = HTTPError("https://api.github.com", 429, "ignored", headers, None)
        with self.assertRaises(GitHubRateLimitError) as caught:
            client.get("/search/repositories")
        self.assertIn("retry after 30 seconds", str(caught.exception))
        self.assertIn("1234567890", str(caught.exception))

    def test_http_403_is_rate_limited_only_with_backoff_evidence(self):
        client = GitHubClient()
        client._opener = Mock()
        cases = (
            ({"X-RateLimit-Remaining": "0"}, GitHubRateLimitError),
            ({"Retry-After": "60"}, GitHubRateLimitError),
            ({"X-RateLimit-Remaining": "12"}, GitHubAccessError),
        )
        for headers, expected in cases:
            headers = {"X-RateLimit-Reset": "1234567890", **headers}
            client._opener.open.side_effect = HTTPError("https://api.github.com", 403, "ignored", headers, None)
            with self.subTest(headers=headers), self.assertRaises(GitHubError) as caught:
                client.get("/repos/owner/example")
            self.assertIs(type(caught.exception), expected)

    def test_graphql_rate_limit_error_can_arrive_in_http_200(self):
        client = GitHubClient()
        client._opener = Mock()
        response = FakeResponse(b'{"errors":[{"type":"RATE_LIMITED"}]}')
        response.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1234567890"}
        client._opener.open.return_value = response
        with patch.dict("os.environ", {"GITHUB_TOKEN": "test-token"}), self.assertRaises(GitHubRateLimitError) as caught:
            client.linked_work_pull_requests("owner/example", 1)
        self.assertIn("1234567890", str(caught.exception))
        self.assertEqual(client._opener.open.call_count, 1)

    def test_transport_rejects_invalid_json_and_oversized_payloads(self):
        from oss_sweep import github
        for data in [b"[]", b"{bad", b"x" * (github.MAX_RESPONSE_BYTES + 1)]:
            client = GitHubClient()
            client._opener = Mock()
            client._opener.open.return_value = FakeResponse(data)
            with self.subTest(length=len(data)), self.assertRaises(GitHubError):
                client.get("/search/repositories")

    def test_malformed_search_items_raise_a_deliberate_error(self):
        client = GitHubClient()
        for items in [[None], [{}], "not-an-array"]:
            client.get = Mock(return_value={"total_count": 1, "items": items})
            with self.subTest(items=items), self.assertRaises(GitHubError):
                client.discover("python", 1)


if __name__ == "__main__":
    unittest.main()
