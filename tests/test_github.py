import base64
import io
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from oss_sweep.github import GitHubClient, GitHubError, _NoRedirect


def repository(name, **overrides):
    result = {"full_name": f"owner/{name}", "html_url": f"https://github.com/owner/{name}",
              "private": False, "archived": False, "disabled": False, "fork": False,
              "stargazers_count": 12, "license": {"spdx_id": "MIT"}}
    result.update(overrides)
    return result


class FakeResponse(io.BytesIO):
    status = 200


class GitHubTests(unittest.TestCase):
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
        with self.assertRaises(GitHubError) as caught:
            client.get("/search/repositories")
        self.assertIn("retry after 30 seconds", str(caught.exception))
        self.assertIn("1234567890", str(caught.exception))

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
