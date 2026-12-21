"""Read-only issue enumeration, lossless cursors, and bounded context tests."""

import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from oss_sweep.github import GitHubClient, GitHubError, GitHubRateLimitError


REPOSITORY = "owner/example"
STAMP = "2026-11-15T10:20:30Z"
METADATA = {"full_name": REPOSITORY, "private": False, "archived": False, "disabled": False, "fork": False}


def issue(identity, **overrides):
    result = {"number": identity, "title": f"Issue {identity}", "body": "Reproduction details\n",
              "html_url": f"https://github.com/{REPOSITORY}/issues/{identity}",
              "state": "open", "labels": [{"name": "bug"}], "comments": 0,
              "created_at": STAMP, "updated_at": STAMP}
    result.update(overrides)
    return result


def comment(identity, number=7, **overrides):
    result = {"id": identity, "html_url": f"https://github.com/{REPOSITORY}/issues/{number}#issuecomment-{identity}",
              "body": f"Discussion {identity}", "updated_at": STAMP}
    result.update(overrides)
    return result


class FakeResponse(io.BytesIO):
    status = 200


def pull_request_link_response(closing=(), timeline=(), next_cursor=None, body="", reporter=None, comments=(), commits=()):
    return {"data": {"repository": {"isPrivate": False, "isArchived": False, "isDisabled": False,
                "issue": {"url": f"https://github.com/{REPOSITORY}/issues/7", "bodyHTML": body,
                          "author": {"login": reporter} if reporter else None,
                          "comments": {"nodes": list(comments)},
                          "commitReferences": {"nodes": list(commits)},
                          "closedByPullRequestsReferences": {"nodes": list(closing)},
                          "timelineItems": {"nodes": list(timeline), "pageInfo": {
                              "hasNextPage": next_cursor is not None, "endCursor": next_cursor}}}}}}


def pull_reference(number, repo=REPOSITORY):
    return f'<a data-hovercard-type="pull_request" href="https://github.com/{repo}/pull/{number}">#{number}</a>'


def rendered_comment(body, author="contributor", *, minimized=False):
    return {"bodyHTML": body, "author": {"login": author} if author else None, "isMinimized": minimized}


def pull_response(number, reporter, state="open"):
    return {"number": number, "html_url": f"https://github.com/{REPOSITORY}/pull/{number}", "state": state,
            "user": {"login": reporter}, "base": {"repo": METADATA}}


def cross_reference(body_html, number=19, state="OPEN", repository=REPOSITORY,
                    base_branch="develop", merged_at=None, title=""):
    return {"__typename": "CrossReferencedEvent", "isCrossRepository": repository != REPOSITORY,
            "source": {"__typename": "PullRequest", "number": number, "state": state,
                       "url": f"https://github.com/{repository}/pull/{number}", "bodyHTML": body_html, "title": title,
                       "baseRefName": base_branch, "mergedAt": merged_at,
                       "repository": {"nameWithOwner": repository, "isPrivate": False}}}


def commit_reference(*pulls, repository=REPOSITORY, direct=True):
    source = {"nameWithOwner": repository, "isPrivate": False}
    return {"__typename": "ReferencedEvent", "isDirectReference": direct,
            "isCrossRepository": repository != REPOSITORY, "commitRepository": source,
            "commit": {"oid": "a" * 40, "repository": source,
                       "associatedPullRequests": {"nodes": list(pulls)}}}


class GitHubIssuesTests(unittest.TestCase):
    def client(self, pages):
        client = GitHubClient()
        client.get = Mock(return_value=dict(METADATA))
        client.get_list = Mock(side_effect=pages)
        return client

    def test_open_linked_pull_request_uses_a_bounded_read_only_query(self):
        client = GitHubClient()
        client._opener = Mock()
        url = "https://github.com/owner/another/pull/19"
        nodes = [{"number": 19, "state": "OPEN", "url": url,
                  "repository": {"nameWithOwner": "owner/another", "isPrivate": False}}]
        with patch.dict("os.environ", {"GH_TOKEN": "test-token"}, clear=True):
            client._opener.open.return_value = FakeResponse(json.dumps(pull_request_link_response(closing=nodes)).encode())
            self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7), url)
            request = client._opener.open.call_args.args[0]
            payload = json.loads(request.data)
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.full_url, "https://api.github.com/graphql")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
            self.assertEqual({k: payload["variables"][k] for k in ("owner", "name", "number")},
                             {"owner": "owner", "name": "example", "number": 7})
            self.assertIn("first: 1, includeClosedPrs: false", payload["query"])
            nodes[0]["repository"]["isPrivate"] = True
            client._opener.open.return_value = FakeResponse(json.dumps(pull_request_link_response(closing=nodes)).encode())
            with self.assertRaises(GitHubError):
                client.open_linked_pull_request(REPOSITORY, 7)
            client._opener.open.return_value = FakeResponse(json.dumps(pull_request_link_response()).encode())
            self.assertIsNone(client.open_linked_pull_request(REPOSITORY, 7))

    def test_open_linked_pull_request_rejects_incomplete_responses_and_requires_a_token(self):
        client = GitHubClient()
        client._opener = Mock()
        with patch.dict("os.environ", clear=True):
            with self.assertRaisesRegex(GitHubError, "GITHUB_TOKEN"):
                client.open_linked_pull_request(REPOSITORY, 7)
        client._opener.open.assert_not_called()
        with patch.dict("os.environ", {"GITHUB_TOKEN": "test-token"}):
            client._opener.open.return_value = FakeResponse(b'{"data": null, "errors": [{"message": "private detail"}]}')
            with self.assertRaises(GitHubError) as caught:
                client.open_linked_pull_request(REPOSITORY, 7)
        self.assertNotIn("private detail", str(caught.exception))

    def test_open_pr_with_current_same_repository_work_claim_is_linked(self):
        client = GitHubClient()
        anchor = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        timeline = [
            cross_reference(f"<p>See {anchor}</p>", 15),
            cross_reference(f"<p>This does not fix {anchor}</p>", 16),
            cross_reference(f"<p>This doesn\u2019t fix {anchor}</p>", 24),
            cross_reference(f"<blockquote>Fixes {anchor}</blockquote>", 17),
            cross_reference("<p>The previous reference was removed.</p>", 18),
            cross_reference(f"<p>Fixes {anchor}</p>", 20, state="CLOSED"),
            cross_reference(f"<p>Fixes {anchor}</p>", 21, repository="other/project"),
            cross_reference(f"<pre><code>Fixes {anchor}</code></pre>", 22),
            cross_reference(f"<p>Fixes {anchor.replace('/7', '/70')}</p>", 23),
        ]
        with patch.object(client, "_request_json", side_effect=[
            pull_request_link_response(timeline=timeline, next_cursor="next-page"),
            pull_request_link_response(timeline=[cross_reference(f"<p>Fixing the tests and solving {anchor}.</p>")]),
        ]) as request:
            self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7), f"https://github.com/{REPOSITORY}/pull/19")
        self.assertEqual(request.call_args.kwargs["payload"]["variables"]["after"], "next-page")

    def test_open_pr_claims_every_issue_in_a_standalone_closing_list(self):
        client = GitHubClient()
        issue_links = [
            f'<a data-hovercard-type="issue" href="https://github.com/{REPOSITORY}/issues/{number}">#{number}</a>'
            for number in (11, 33, 7)
        ]
        closing_list = ", ".join(issue_links)
        body = f'<p><span class="issue-keyword">Fixes</span> {closing_list}.</p>'
        long_suffix = " still needs a fix " + " " * 210
        ignored = [
            cross_reference(f"<blockquote>{body}</blockquote>", 20),
            cross_reference(f"<p>Discusses {closing_list}.</p>", 21),
            cross_reference(f"<p>Does not fix {closing_list}.</p>", 22),
            cross_reference(f"<p>Fixes {closing_list}, which needs its own fix.</p>", 23),
            cross_reference(f"<p>Fixes {issue_links[0]}.</p><p>See {issue_links[-1]}.</p>", 24),
            cross_reference(f"<p>Fixes {issue_links[0]}, see {issue_links[-1]}.</p>", 25),
            cross_reference(f"<p>See {issue_links[0]} Fixes {closing_list}.</p>", 26),
            cross_reference(f"<p>Fixes {closing_list}{long_suffix}.</p>", 27),
            cross_reference(f"<p>Fixes{closing_list}.</p>", 28),
            cross_reference(f"<p>Fixes: {closing_list}.</p>", 29),
        ]
        with patch.object(client, "_request_json", side_effect=[
            pull_request_link_response(timeline=ignored),
            pull_request_link_response(timeline=[*ignored, cross_reference(body)]),
        ]):
            self.assertIsNone(client.open_linked_pull_request(REPOSITORY, 7))
            self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7), f"https://github.com/{REPOSITORY}/pull/19")

    def test_issue_commit_references_show_associated_prs_after_strict_scan(self):
        client = GitHubClient()
        merged = cross_reference("", 238, state="MERGED", merged_at=STAMP)["source"]
        open_pr = cross_reference("", 239)["source"]
        closed_pr = cross_reference("", 240, state="CLOSED")["source"]
        foreign_pr = cross_reference("", 241, repository="other/project")["source"]
        malformed_pr = {**open_pr, "url": "https://github.com/owner/example/pull/99"}
        commits = [
            commit_reference(merged, closed_pr, malformed_pr),
            commit_reference(merged, open_pr, foreign_pr),
            commit_reference(cross_reference("", 242)["source"], repository="someone/example"),
            commit_reference(cross_reference("", 243)["source"], direct=False),
            {"__typename": "ReferencedEvent", "isCrossRepository": False, "commit": None},
        ]
        first_page = pull_request_link_response(commits=commits, next_cursor="later")
        empty_page = pull_request_link_response()
        anchor = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        claim_page = pull_request_link_response(timeline=[cross_reference(f"<p>Fixes {anchor}.</p>")])
        with patch.object(client, "_request_json", side_effect=[first_page, empty_page, first_page, claim_page]) as request:
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                {"state": "MERGED", "url": merged["url"], "source": "commit",
                 "base_branch": "develop", "merged_at": STAMP},
                {"state": "OPEN", "url": open_pr["url"], "source": "commit"},
            ]))
            first_query = request.call_args_list[0].kwargs["payload"]
            self.assertIn("itemTypes: [REFERENCED_EVENT]", first_query["query"])
            self.assertIn("associatedPullRequests", first_query["query"])
            self.assertFalse(request.call_args.kwargs["payload"]["variables"]["readComments"])
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7),
                             (f"https://github.com/{REPOSITORY}/pull/19", None, []))
            self.assertEqual(request.call_count, 4)

    def test_issue_commit_references_ignore_oversized_optional_connections(self):
        client = GitHubClient()
        pr = cross_reference("", 239)["source"]
        oversized_timeline = pull_request_link_response(commits=[commit_reference(pr)] * 6)
        oversized_pulls = pull_request_link_response(commits=[commit_reference(*([pr] * 4))])
        with patch.object(client, "_request_json", side_effect=[oversized_timeline, oversized_pulls]):
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, []))
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, []))

    def test_issue_commit_reference_errors_do_not_hide_other_evidence(self):
        client = GitHubClient()
        anchor = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        pr = cross_reference("", 239)["source"]
        response = pull_request_link_response(commits=[commit_reference(pr)], timeline=[
            cross_reference(f"<p>See {anchor}.</p>"),
        ])
        optional_error = {"path": ["repository", "issue", "commitReferences", "nodes", 0, "commit"]}
        strict_error = {"path": ["repository", "issue", "timelineItems"]}
        with patch.object(client, "_request_json", side_effect=[
            {**response, "errors": [optional_error]},
            {**response, "errors": [optional_error, strict_error]},
        ]):
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                {"state": "OPEN", "url": f"https://github.com/{REPOSITORY}/pull/19"},
            ]))
            with self.assertRaises(GitHubError):
                client.issue_pull_request_links(REPOSITORY, 7)

        response["errors"] = [{**optional_error, "extensions": {"code": "RATE_LIMITED"}}]
        client._opener = Mock()
        client._opener.open.return_value = FakeResponse(json.dumps(response).encode())
        with patch.dict("os.environ", {"GH_TOKEN": "test-token"}, clear=True):
            with self.assertRaises(GitHubRateLimitError):
                client.issue_pull_request_links(REPOSITORY, 7)
        client._opener.open.assert_called_once()

    def test_checked_related_issue_template_marks_open_work(self):
        client = GitHubClient()
        anchor = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        checked = '<input type="checkbox" class="task-list-item-checkbox" checked="">'
        item = f'<ul class="contains-task-list"><li class="task-list-item">{checked} Related to {anchor}</li></ul>'
        template = f'<h2>Related Issue</h2>{item}'
        ignored = [
            cross_reference(item, 10),
            cross_reference(template.replace(' checked=""', ''), 11),
            cross_reference(template.replace('Related to ', 'Not related to '), 12),
            cross_reference(f'<blockquote>{template}</blockquote>', 13),
            cross_reference(f'<h2>Related Issue</h2><h2>Notes</h2>{item}', 14),
            cross_reference(template.replace('/7"', '/70"'), 15),
            cross_reference(template, 16, state="MERGED", merged_at=STAMP),
            cross_reference(template.replace("</li>", ", which this PR does not address.</li>"), 17),
            cross_reference(template.replace("</li>", f" and {anchor}</li>"), 18),
            cross_reference(
                f"<h2>Related Issue</h2><ul><li>{checked} Checklist note<p>Related to {anchor}</p></li></ul>", 20
            ),
            cross_reference(template.replace(checked, "[x]"), 21),
            cross_reference(template.replace("#7</a>", "an issue this PR does not address</a>"), 22),
        ]
        with patch.object(client, "_request_json", return_value=pull_request_link_response(timeline=ignored)):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7), (None, None))
        with patch.object(client, "_request_json", return_value=pull_request_link_response(
                timeline=[*ignored, cross_reference(template)])):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7),
                             (f"https://github.com/{REPOSITORY}/pull/19", None))

    def test_open_and_merged_issue_description_links_are_advisory(self):
        client = GitHubClient()
        body = f"<p>Compare {pull_reference(12)} and {pull_reference(13)}.</p>"
        merged = pull_response(13, "another-author", state="closed")
        merged["base"] = {**merged["base"], "ref": "develop"}
        merged.update(merged=True, merged_at=STAMP)
        for reporter in ("Writer", None):
            with self.subTest(reporter=reporter):
                response = pull_request_link_response(body=body, reporter=reporter)
                with patch.object(client, "_request_json", return_value=response):
                    with patch.object(client, "get", side_effect=[pull_response(12, "another-author"), merged]) as get:
                        self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                            {"state": "OPEN", "url": f"https://github.com/{REPOSITORY}/pull/12"},
                            {"state": "MERGED", "url": f"https://github.com/{REPOSITORY}/pull/13",
                             "base_branch": "develop", "merged_at": STAMP},
                        ]))
                    self.assertEqual([call.args[0] for call in get.call_args_list],
                                     [f"/repos/{REPOSITORY}/pulls/12", f"/repos/{REPOSITORY}/pulls/13"])

    def test_matching_author_comment_claim_overrides_a_description_reference(self):
        client = GitHubClient()
        body = f"<p>See {pull_reference(12)} for comparison.</p>"
        comments = [rendered_comment(f"<p>I submitted a pull request: {pull_reference(12)}.</p>", author="Writer")]
        response = pull_request_link_response(body=body, reporter="Writer", comments=comments)
        with patch.object(client, "_request_json", return_value=response):
            with patch.object(client, "get", return_value=pull_response(12, "writer")) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (
                    f"https://github.com/{REPOSITORY}/pull/12", None, [],
                ))
            get.assert_called_once_with(f"/repos/{REPOSITORY}/pulls/12")

    def test_issue_description_checks_an_explicit_proposed_fix_by_another_author(self):
        client = GitHubClient()
        body = f"<p>A fix is proposed in {pull_reference(12)}.</p>"
        with patch.object(client, "_request_json", return_value=pull_request_link_response(body=body)):
            with patch.object(client, "get", return_value=pull_response(12, "another-author")):
                self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7),
                                 f"https://github.com/{REPOSITORY}/pull/12")

    def test_issue_description_ignores_closed_quoted_and_unrelated_references(self):
        client = GitHubClient()
        body = (
            f"<blockquote>A fix is proposed in {pull_reference(11)}.</blockquote>"
            f"<p>A fix is proposed in {pull_reference(12, 'other/project')}.</p>"
            f"<p>No fix is proposed in {pull_reference(16)}.</p>"
            f"<p>It was not resolved by {pull_reference(17)}.</p>"
            f"<p>A fix is proposed in {pull_reference(14)}.</p>"
            f"<p>See {pull_reference(13)} for context.</p>"
            f'<p>See <a href="https://github.com/{REPOSITORY}/pull/15">this link</a>.</p>'
        )
        first = pull_request_link_response(body=body, reporter="writer", next_cursor="more")
        second = pull_request_link_response(body=body, reporter="writer")
        with patch.object(client, "_request_json", side_effect=[first, second]):
            with patch.object(client, "get", side_effect=[
                pull_response(14, "writer", state="closed"),
                pull_response(13, "another-author"),
            ]) as get:
                self.assertIsNone(client.open_linked_pull_request(REPOSITORY, 7))
            self.assertEqual([call.args[0] for call in get.call_args_list],
                             [f"/repos/{REPOSITORY}/pulls/14", f"/repos/{REPOSITORY}/pulls/13"])

    def test_issue_comment_recognizes_an_open_pr_announced_by_its_author(self):
        client = GitHubClient()
        announcement = rendered_comment(
            f"<p>PR is up: {pull_reference(12)}</p><p>The regression passed.</p>", "Contributor"
        )
        followup = rendered_comment(f"<p>Fixed in {pull_reference(12)}.</p>", "Contributor")
        response = pull_request_link_response(comments=[announcement, followup])
        with patch.object(client, "_request_json", return_value=response) as request:
            with patch.object(client, "get", return_value=pull_response(12, "contributor")) as get:
                self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7),
                                 f"https://github.com/{REPOSITORY}/pull/12")
            get.assert_called_once_with(f"/repos/{REPOSITORY}/pulls/12")
        self.assertEqual(request.call_args.kwargs["payload"]["variables"]["commentLimit"], 10)

    def test_issue_comment_reports_a_merged_reference_for_manual_review(self):
        client = GitHubClient()
        comment = rendered_comment(f"<p>This looks like it has already been handled. {pull_reference(12)} changed the workflow.</p>")
        pr = pull_response(12, "maintainer", state="closed")
        pr.update(merged=True, merged_at=STAMP)
        pr["base"]["ref"] = "main"
        with patch.object(client, "_request_json", return_value=pull_request_link_response(comments=[comment])):
            with patch.object(client, "get", return_value=pr) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [{
                    "url": f"https://github.com/{REPOSITORY}/pull/12",
                    "state": "MERGED", "source": "comment", "base_branch": "main", "merged_at": STAMP,
                }]))
            get.assert_called_once_with(f"/repos/{REPOSITORY}/pulls/12")

    def test_issue_comments_do_not_turn_contextual_links_into_work_claims(self):
        client = GitHubClient()
        comments = [
            rendered_comment(f"<p>See {pull_reference(11)} for context.</p>"),
            rendered_comment(f"<blockquote>PR is up: {pull_reference(12)}</blockquote>"),
            rendered_comment(f"<p>No, this is not a fix implemented in {pull_reference(13)}.</p>"),
            rendered_comment(f"<p>PR is up: {pull_reference(14)}</p>", minimized=True),
            rendered_comment(f"<p>PR is up: {pull_reference(15, 'other/project')}</p>"),
            rendered_comment(f"<p>PR is up: {pull_reference(16)}</p>", author=None),
            rendered_comment(f"<p>PR is up: {pull_reference(17)}</p>"),
            rendered_comment(f"<p>PR is up: {pull_reference(18)}</p>"),
            rendered_comment(
                f"<p>I opened a pull request: {pull_reference(19)} for a typo, unrelated to this issue.</p>"
            ),
            rendered_comment(f"<p>The unrelated documentation typo was fixed in {pull_reference(20)}.</p>"),
        ]
        with patch.object(client, "_request_json", side_effect=[
            pull_request_link_response(comments=comments, next_cursor="more"),
            pull_request_link_response(),
        ]) as request:
            with patch.object(client, "get", side_effect=[
                pull_response(18, "contributor", state="closed"), pull_response(17, "another-author"),
                pull_response(20, "contributor"), pull_response(19, "contributor"), pull_response(11, "contributor"),
            ]) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                    {"url": f"https://github.com/{REPOSITORY}/pull/{number}", "state": "OPEN", "source": "comment"}
                    for number in (20, 19, 17, 11)
                ]))
            self.assertEqual([call.args[0] for call in get.call_args_list],
                             [f"/repos/{REPOSITORY}/pulls/{number}" for number in (18, 17, 20, 19, 11)])
        self.assertEqual([call.kwargs["payload"]["variables"]["readComments"] for call in request.call_args_list],
                         [True, False])

    def test_comment_advice_lookup_failure_preserves_screening_and_uses_the_budget(self):
        client = GitHubClient()
        comments = [rendered_comment(f"<p>See {pull_reference(number)} for comparison.</p>") for number in range(11, 18)]
        with patch.object(client, "_request_json", return_value=pull_request_link_response(comments=comments)):
            response = [GitHubError("GitHub returned HTTP 404"), *(pull_response(n, "writer") for n in range(16, 12, -1))]
            with patch.object(client, "get", side_effect=response) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                    {"url": f"https://github.com/{REPOSITORY}/pull/{number}", "state": "OPEN", "source": "comment"}
                    for number in range(16, 12, -1)
                ]))
            self.assertEqual(get.call_count, 5)

    def test_confirmed_timeline_claim_takes_precedence_over_comment_references(self):
        client = GitHubClient()
        comment = rendered_comment(f"<p>See {pull_reference(401)} for context.</p>")
        issue_url = f"https://github.com/{REPOSITORY}/issues/7"
        first_page = pull_request_link_response(comments=[comment], next_cursor="more")
        second_page = pull_request_link_response(timeline=[cross_reference(f'<p>Fixes <a href="{issue_url}">#7</a></p>')])
        with patch.object(client, "_request_json", side_effect=[first_page, second_page]) as request:
            with patch.object(client, "get", side_effect=GitHubRateLimitError("REST limit reached")) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7),
                                 (f"https://github.com/{REPOSITORY}/pull/19", None, []))
        self.assertEqual(request.call_count, 2)
        get.assert_not_called()

    def test_newest_confirmed_comment_claim_takes_precedence_over_older_comments(self):
        client = GitHubClient()
        old = rendered_comment("".join(f"<p>PR is up: {pull_reference(n)}</p>" for n in range(30, 36)))
        new = rendered_comment(f"<p>PR is up: {pull_reference(12)}</p>", "writer")
        response = pull_request_link_response(comments=[old, new])
        with patch.object(client, "_request_json", return_value=response):
            with patch.object(client, "get", return_value=pull_response(12, "writer")) as get:
                self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7),
                                 (f"https://github.com/{REPOSITORY}/pull/12", None, []))
        get.assert_called_once_with(f"/repos/{REPOSITORY}/pulls/12")

    def test_issue_comment_and_description_share_the_pr_lookup_limit(self):
        client = GitHubClient()
        body = f"<p>A fix is proposed in {pull_reference(12)}.</p>"
        comments = [rendered_comment(f"<p>PR is up: {pull_reference(number)}</p>")
                    for number in range(13, 18)]
        response = pull_request_link_response(body=body, comments=comments)
        with patch.object(client, "_request_json", return_value=response):
            closed = [pull_response(number, "contributor", state="closed") for number in (12, 17, 16, 15, 14)]
            with patch.object(client, "get", side_effect=closed) as get:
                with self.assertRaisesRegex(GitHubError, "exceed the pull request lookup limit"):
                    client.open_linked_pull_request(REPOSITORY, 7)
                self.assertEqual(get.call_count, 5)
            with patch.object(client, "get", return_value=pull_response(12, "other-author")) as get:
                self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7),
                                 f"https://github.com/{REPOSITORY}/pull/12")
                get.assert_called_once_with(f"/repos/{REPOSITORY}/pulls/12")

    def test_issue_description_checks_pr_identity_and_defers_excess_links(self):
        client = GitHubClient()
        body = f"<p>A fix is proposed in {pull_reference(12)}.</p>"
        with patch.object(client, "_request_json", return_value=pull_request_link_response(body=body)):
            with patch.object(client, "get", return_value=pull_response(13, "writer")):
                with self.assertRaisesRegex(GitHubError, "verifiable public pull request link data"):
                    client.open_linked_pull_request(REPOSITORY, 7)
        body = " ".join(pull_reference(number) for number in range(11, 17))
        with patch.object(client, "_request_json", return_value=pull_request_link_response(body=body)):
            with patch.object(client, "get") as get:
                with self.assertRaisesRegex(GitHubError, "exceeds the pull request lookup limit"):
                    client.open_linked_pull_request(REPOSITORY, 7)
                get.assert_not_called()

    def test_incomplete_pull_request_reference_search_does_not_clear_issue(self):
        client = GitHubClient()
        with patch.object(client, "_request_json", side_effect=[
            pull_request_link_response(next_cursor=f"page-{number}") for number in range(3)
        ]):
            with self.assertRaisesRegex(GitHubError, "reached its page limit"):
                client.open_linked_pull_request(REPOSITORY, 7)
        with patch.object(client, "_request_json", return_value=pull_request_link_response(next_cursor="repeated")):
            with self.assertRaisesRegex(GitHubError, "verifiable public pull request link data"):
                client.open_linked_pull_request(REPOSITORY, 7)

    def test_open_pr_title_claims_the_exact_same_repository_issue(self):
        client = GitHubClient()
        reference = f'<p>Thanks for the report in <a href="https://github.com/{REPOSITORY}/issues/7">#7</a>.</p>'
        ignored = [
            cross_reference(reference, 15, title="Investigate a parser issue (#7)"),
            cross_reference(reference, 16, title="Fix another parser issue (#70)"),
            cross_reference(reference, 17, title="Fix a parser issue (discussed in #7)"),
            cross_reference(reference, 18, title="Fix the parser, but not this issue (#7)"),
            cross_reference(reference, 20, title="Do not fix a parser issue (#7)"),
            cross_reference(reference, 21, title="Fix a parser issue (#7)", repository="other/project"),
        ]
        with patch.object(client, "_request_json", side_effect=[
            pull_request_link_response(timeline=ignored),
            pull_request_link_response(timeline=[*ignored, cross_reference(
                reference, title="Fix deferred input batching (#7)"
            )]),
        ]):
            self.assertIsNone(client.open_linked_pull_request(REPOSITORY, 7))
            self.assertEqual(client.open_linked_pull_request(REPOSITORY, 7), f"https://github.com/{REPOSITORY}/pull/19")

    def test_newest_merged_claim_is_reported_and_does_not_stop_the_open_search(self):
        client = GitHubClient()
        body = f'<p>Fixes <a href="https://github.com/{REPOSITORY}/issues/7">#7</a></p>'
        older = cross_reference(body, 18, "MERGED", merged_at="2024-02-03T00:00:00Z")
        newer = cross_reference(body.replace("Fixes", "Fixes:"), 19, "MERGED",
                                base_branch="release", merged_at="2024-03-03T00:00:00Z")
        plain = cross_reference(body.replace("Fixes", "See"), 20, "MERGED", merged_at="2024-04-03T00:00:00Z")
        first = pull_request_link_response(timeline=[older], next_cursor="more")
        colon_in_open_pr = cross_reference(body.replace("Fixes", "Is there a fix:"), 22)
        incomplete_merge = cross_reference(body, 23, "MERGED")
        second = pull_request_link_response(timeline=[newer, plain, older, colon_in_open_pr, incomplete_merge])
        with patch.object(client, "_request_json", side_effect=[first, second]):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7), (None, {
                "state": "MERGED", "url": f"https://github.com/{REPOSITORY}/pull/19",
                "base_branch": "release", "merged_at": "2024-03-03T00:00:00Z",
            }))
        second = pull_request_link_response(timeline=[incomplete_merge, cross_reference(body, 21)])
        with patch.object(client, "_request_json", side_effect=[first, second]):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7),
                             (f"https://github.com/{REPOSITORY}/pull/21", None))

    def test_merged_pr_title_claim_is_advisory(self):
        client = GitHubClient()
        prior = cross_reference("<p>Earlier work</p>", state="MERGED", title="Fix a parser issue (#7)",
                                merged_at=STAMP)
        with patch.object(client, "_request_json", return_value=pull_request_link_response(timeline=[prior])):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7), (None, {
                "state": "MERGED", "url": f"https://github.com/{REPOSITORY}/pull/19",
                "base_branch": "develop", "merged_at": STAMP,
            }))

    def test_visible_pull_request_references_are_deduplicated_across_pages(self):
        client = GitHubClient()
        link = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        body = f"<p>Regression test for issue {link}</p>"
        opened = cross_reference(body, 18)
        merged = cross_reference(body, 19, "MERGED", base_branch="dev", merged_at=STAMP)
        closed = cross_reference(f"<p>Fixes {link}</p>", 24, "CLOSED")
        invalid_url = cross_reference(body, 20, "MERGED", merged_at=STAMP)
        invalid_url["source"]["url"] += "?invalid"
        first = pull_request_link_response(timeline=[opened, merged, closed], next_cursor="more")
        second = pull_request_link_response(timeline=[
            opened,
            invalid_url,
            cross_reference(f"<blockquote>{body}</blockquote>", 21),
            cross_reference(f"<p><code>{link}</code></p>", 22),
            cross_reference(f"<p><del>{link}</del></p>", 23),
            closed,
            cross_reference(body.replace("/issues/7", "/issues/70"), 26),
            cross_reference("<p>Regression test for issue #7</p>", 27),
            cross_reference(f"<!-- {body} -->", 28),
            cross_reference(f"<blockquote>{body}</blockquote>", 29, "CLOSED"),
        ])
        with patch.object(client, "_request_json", side_effect=[first, second]) as query:
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                {"state": "OPEN", "url": f"https://github.com/{REPOSITORY}/pull/18"},
                {"state": "MERGED", "url": f"https://github.com/{REPOSITORY}/pull/19",
                 "base_branch": "dev", "merged_at": STAMP},
                {"state": "CLOSED", "url": f"https://github.com/{REPOSITORY}/pull/24"},
            ]))
            self.assertEqual([call.kwargs["payload"]["variables"]["after"] for call in query.call_args_list],
                             [None, "more"])
        with patch.object(client, "_request_json", side_effect=[first, second]):
            self.assertEqual(client.linked_work_pull_requests(REPOSITORY, 7), (None, None))

    def test_public_cross_repository_prs_are_advisory_when_they_link_to_the_issue(self):
        client = GitHubClient()
        link = f'<a href="https://github.com/{REPOSITORY}/issues/7">owner/example#7</a>'
        body = f"<p>Fixes the configuration error in {link}.</p>"
        opened = cross_reference(body, 19, repository="upstream/library")
        merged = cross_reference(body, 20, "MERGED", repository="upstream/library", merged_at=STAMP)
        private = cross_reference(body, 21, repository="private/library")
        private["source"]["repository"]["isPrivate"] = True
        malformed = cross_reference(body, 22, repository="upstream/library")
        malformed["source"]["url"] += "?invalid"
        wrong_issue = cross_reference(body.replace("/issues/7", "/issues/70"), 23, repository="upstream/library")
        bare_number = cross_reference("<p>Fixes #7</p>", 24, repository="upstream/library")
        quoted = cross_reference(f"<blockquote>{body}</blockquote>", 25, repository="upstream/library")
        removed_link = cross_reference("<p>Updated description</p>", 26, repository="upstream/library")
        nodes = [opened, merged, private, malformed, wrong_issue, bare_number, quoted, removed_link]
        with patch.object(client, "_request_json", return_value=pull_request_link_response(timeline=nodes)):
            self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), (None, None, [
                {"state": "OPEN", "url": "https://github.com/upstream/library/pull/19", "source": "cross_repository"},
                {"state": "MERGED", "url": "https://github.com/upstream/library/pull/20",
                 "base_branch": "develop", "merged_at": STAMP, "source": "cross_repository"},
            ]))

    def test_confirmed_claims_take_precedence_over_visible_references(self):
        client = GitHubClient()
        link = f'<a href="https://github.com/{REPOSITORY}/issues/7">#7</a>'
        visible = cross_reference(f"<p>Regression test for issue {link}</p>", 18)
        claimed_url = f"https://github.com/{REPOSITORY}/pull/19"
        for state, assessment in (
            ("OPEN", (claimed_url, None, [])),
            ("MERGED", (None, {"state": "MERGED", "url": claimed_url,
                              "base_branch": "develop", "merged_at": STAMP}, [])),
        ):
            with self.subTest(state=state):
                claim = cross_reference(f"<p>Fixes {link}</p>", state=state, merged_at=STAMP)
                with patch.object(client, "_request_json",
                                  return_value=pull_request_link_response(timeline=[visible, claim])):
                    self.assertEqual(client.issue_pull_request_links(REPOSITORY, 7), assessment)

    def test_list_transport_accepts_arrays_while_get_stays_object_only(self):
        client = GitHubClient()
        client._opener = Mock()
        client._opener.open.return_value = FakeResponse(b'[{"number":1}]')
        self.assertEqual(client.get_list("/repos/owner/example/issues"), [{"number": 1}])
        request = client._opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://api.github.com/repos/owner/example/issues")
        for method, payload in ((client.get, b"[]"), (client.get_list, b"{}")):
            client._opener.open.return_value = FakeResponse(payload)
            with self.assertRaises(GitHubError):
                method("/repos/owner/example/issues")

    def test_issue_array_transport_retains_size_bounds_and_redacts_failures(self):
        client = GitHubClient()
        client._opener = Mock()
        errors = [HTTPError("https://secret.example", 403, "secret-key", {}, None), URLError("secret-key")]
        for error in errors:
            client._opener.open.side_effect = error
            with self.assertRaises(GitHubError) as caught:
                client.get_list("/repos/owner/example/issues")
            self.assertNotIn("secret", str(caught.exception))
        client._opener.open.side_effect = None
        for payload in (b"{invalid", b"\xff", b"[" * 10000 + b"0" + b"]" * 10000):
            client._opener.open.return_value = FakeResponse(payload)
            with self.assertRaises(GitHubError):
                client.get_list("/repos/owner/example/issues")
        with patch("oss_sweep.github.MAX_RESPONSE_BYTES", 10):
            client._opener.open.return_value = FakeResponse(b"x" * 11)
            with self.assertRaises(GitHubError):
                client.get_list("/repos/owner/example/issues")

    def test_all_issue_enumeration_passes_one_thousand_without_search(self):
        records = [issue(number) for number in range(1, 1106)]
        client = self.client([records[offset:offset + 100] for offset in range(0, len(records), 100)])
        result = client.issues(REPOSITORY, state="all", labels=("bug", "help wanted"), limit=None)
        self.assertEqual(result["returned"], 1105)
        self.assertEqual(result["scanned"], 1105)
        self.assertEqual(result["pages"], 12)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["next_page"])
        self.assertEqual([entry["number"] for entry in result["issues"]], list(range(1, 1106)))
        for call in client.get_list.call_args_list:
            self.assertEqual(call.args[0], "/repos/owner/example/issues")
            self.assertEqual(call.args[1]["per_page"], 100)
            self.assertEqual(call.args[1]["sort"], "created")
            self.assertEqual(call.args[1]["direction"], "asc")
            self.assertEqual(call.args[1]["labels"], "bug,help wanted")
            self.assertEqual(call.args[1]["state"], "all")

    def test_exact_limits_resume_at_raw_offsets_including_skipped_pull_requests(self):
        first = [{"pull_request": {}, "number": 999}] + [issue(number) for number in range(1, 100)]
        second = [issue(number) for number in range(100, 106)]
        client = self.client([])
        client.get_list.side_effect = lambda path, params: first if params["page"] == 1 else second
        checkpoints = []
        one = client.issues(REPOSITORY, limit=50, on_page=lambda batch, checkpoint: checkpoints.append((batch, checkpoint)))
        self.assertEqual((one["returned"], one["scanned"], one["next_page"], one["next_offset"]), (50, 51, 1, 51))
        self.assertFalse(one["complete"])
        self.assertEqual(checkpoints[0][1], {"next_page": 1, "next_offset": 51, "complete": False})
        two = client.issues(REPOSITORY, limit=50, start_page=one["next_page"], start_offset=one["next_offset"])
        self.assertEqual((two["returned"], two["next_page"], two["next_offset"]), (50, 2, 1))
        three = client.issues(REPOSITORY, limit=None, start_page=two["next_page"], start_offset=two["next_offset"])
        self.assertTrue(three["complete"])
        self.assertEqual([entry["number"] for segment in (one, two, three) for entry in segment["issues"]], list(range(1, 106)))

    def test_full_page_boundary_requires_exhaustion_and_page_caps_have_valid_resume(self):
        client = self.client([[issue(number) for number in range(1, 101)], []])
        first = client.issues(REPOSITORY, limit=100)
        self.assertFalse(first["complete"])
        self.assertEqual((first["next_page"], first["next_offset"]), (2, 0))
        terminal = client.issues(REPOSITORY, limit=None, start_page=2)
        self.assertTrue(terminal["complete"])
        self.assertEqual(terminal["returned"], 0)
        client = self.client([[issue(number) for number in range(1, 101)],
                              [issue(number) for number in range(101, 201)]])
        capped = client.issues(REPOSITORY, limit=None, max_pages=2)
        self.assertFalse(capped["complete"])
        self.assertEqual(capped["returned"], 200)
        self.assertEqual((capped["next_page"], capped["next_offset"]), (3, 0))
        self.assertEqual(client.get_list.call_count, 2)

    def test_each_page_checkpoint_survives_a_caller_interruption(self):
        client = self.client([[issue(number) for number in range(1, 101)]])
        persisted = []
        def checkpoint(batch, cursor):
            persisted.append(([entry["number"] for entry in batch], cursor))
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            client.issues(REPOSITORY, limit=None, on_page=checkpoint)
        self.assertEqual(len(persisted[0][0]), 100)
        self.assertEqual(persisted[0][1], {"next_page": 2, "next_offset": 0, "complete": False})
        self.assertEqual(client.get_list.call_count, 1)

    def test_later_page_failures_preserve_collected_items_and_safe_backoff(self):
        safe_error = "GitHub returned HTTP 429; retry after 30 seconds; rate reset Unix time 12345; no retry was made"
        client = self.client([[issue(number) for number in range(1, 101)], GitHubError(safe_error)])
        result = client.issues(REPOSITORY, limit=None)
        self.assertEqual(result["returned"], 100)
        self.assertFalse(result["complete"])
        self.assertEqual((result["next_page"], result["next_offset"]), (2, 0))
        self.assertIn("retry after 30 seconds", result["error"])
        client = self.client([[issue(number) for number in range(1, 101)], GitHubError("secret-provider-detail")])
        self.assertNotIn("secret", client.issues(REPOSITORY, limit=None)["error"])
        client = self.client([GitHubError("secret-provider-detail")])
        with self.assertRaises(GitHubError) as caught:
            client.issues(REPOSITORY, limit=None)
        self.assertNotIn("secret", str(caught.exception))

    def test_malformed_later_entry_preserves_valid_prefix_and_checkpoint(self):
        client = self.client([[issue(1), None]])
        checkpoints = []
        result = client.issues(REPOSITORY, limit=None, on_page=lambda batch, cursor: checkpoints.append((batch, cursor)))
        self.assertEqual(result["returned"], 1)
        self.assertEqual((result["next_page"], result["next_offset"]), (1, 1))
        self.assertFalse(result["complete"])
        self.assertIn("error", result)
        self.assertEqual(checkpoints[0][1]["next_offset"], 1)

    def test_issue_fields_are_bounded_and_raw_metadata_is_not_exposed(self):
        raw = issue(1, body="x" * 6001, title="t" * 257,
                    labels=[{"name": "l" * 101}] + [{"name": str(index)} for index in range(30)],
                    comments=12, user={"access_token": "secret-extra-field"})
        result = self.client([[raw]]).issues(REPOSITORY)["issues"][0]
        self.assertEqual(len(result["body"]), 6000)
        self.assertEqual(len(result["title"]), 256)
        self.assertEqual(len(result["labels"]), 30)
        self.assertTrue(all(len(label) <= 100 for label in result["labels"]))
        self.assertTrue(result["body_truncated"])
        self.assertTrue(result["title_truncated"])
        self.assertTrue(result["labels_truncated"])
        self.assertEqual(result["comments_total"], 12)
        self.assertNotIn("comments", result)
        self.assertNotIn("secret-extra-field", json.dumps(result))

    def test_issue_and_comment_bodies_remove_ansi_styling_before_truncation(self):
        plain_body = "Details\r\n\t" + "x" * 5990
        client = self.client([[issue(1, body=f"\x1b[32m{plain_body}\x1b[39m")]])
        scanned = client.issues(REPOSITORY)
        self.assertTrue(scanned["complete"])
        self.assertEqual(scanned["issues"][0]["body"], plain_body)
        self.assertFalse(scanned["issues"][0]["body_truncated"])

        client = self.client([[comment(1, body="\t\x1b[38:2::10:20:30mDiscussion\x1b[0m\n")]])
        sampled = client.issue_comments(REPOSITORY, 7, comments_total=1)
        self.assertTrue(sampled["complete"])
        self.assertEqual(sampled["comments"][0]["body"], "\tDiscussion\n")

    def test_issue_text_keeps_rejecting_unexpected_terminal_controls(self):
        cases = [
            {"body": "\x1b[32mStyled\x1b[39m\x07"},
            {"body": "x" * 6001 + "\x1b[32"},
            {"body": "\x1b[2JErase display"},
            {"body": "\x1b]8;;https://example.test\x07Link\x1b]8;;\x07"},
            {"title": "\x1b[32mTitle\x1b[39m"},
            {"labels": [{"name": "\x1b[32mbug\x1b[39m"}]},
        ]
        for overrides in cases:
            client = self.client([])
            client.get.side_effect = [METADATA, issue(1, **overrides)]
            with self.subTest(fields=list(overrides)), self.assertRaisesRegex(GitHubError, "Malformed .* text"):
                client.issue(REPOSITORY, 1)

        client = self.client([[comment(1, body="\x1b[2JErase display")]])
        with self.assertRaisesRegex(GitHubError, "Malformed issue comment body text"):
            client.issue_comments(REPOSITORY, 7, comments_total=1)

    def test_invalid_arguments_fail_before_repository_or_issue_requests(self):
        cases = [{"state": "anything"}, {"labels": "bug"}, {"labels": ["a,b"]}, {"labels": ["bad\nlabel"]},
                 {"labels": ["\ud800"]}, {"limit": 0}, {"limit": True}, {"limit": 10001},
                 {"start_page": 0}, {"start_offset": 100}, {"max_pages": 101}, {"max_pages": False}, {"on_page": "not callable"}]
        for arguments in cases:
            client = self.client([])
            with self.subTest(arguments=list(arguments)), self.assertRaises(ValueError):
                client.issues(REPOSITORY, **arguments)
            client.get.assert_not_called()
            client.get_list.assert_not_called()

    def test_visibility_and_repository_identity_are_checked_before_issue_reads(self):
        for overrides in ({"private": True}, {"archived": True}, {"disabled": True},
                          {"private": "false"}, {"full_name": "someone/else"}):
            client = self.client([])
            client.get.return_value = {**METADATA, **overrides}
            with self.subTest(overrides=overrides), self.assertRaises(GitHubError):
                client.issues(REPOSITORY)
            client.get_list.assert_not_called()
        client = self.client([])
        client.get.return_value = {}
        with self.assertRaises(GitHubError):
            client.issues(REPOSITORY)

    def test_malformed_issue_urls_types_and_timestamps_do_not_escape_normalization(self):
        cases = [{"html_url": "https://evil.test/issues/1"}, {"html_url": "https://github.com/other/repo/issues/1"},
                 {"comments": True}, {"number": False}, {"state": "unknown"}, {"body": []},
                 {"title": "\0private"}, {"updated_at": "2026-99-01T00:00:00Z"}, {"labels": [None]}]
        for overrides in cases:
            with self.subTest(fields=list(overrides)), self.assertRaises(GitHubError):
                self.client([[issue(1, **overrides)]]).issues(REPOSITORY)
        with self.assertRaises(GitHubError):
            self.client([[None]]).issues(REPOSITORY)

    def test_duplicates_are_removed_without_losing_raw_scan_progress(self):
        client = self.client([[issue(number) for number in range(1, 101)], [issue(1), issue(101)]])
        result = client.issues(REPOSITORY, limit=None)
        self.assertEqual(result["returned"], 101)
        self.assertEqual(result["scanned"], 102)
        self.assertTrue(result["complete"])

    def test_one_issue_uses_exact_number_and_rejects_pull_request_or_mismatched_response(self):
        client = GitHubClient()
        client.get = Mock(side_effect=[METADATA, issue(7, state="closed")])
        result = client.issue(REPOSITORY, 7)
        self.assertEqual(result["number"], 7)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(client.get.call_args.args[0], "/repos/owner/example/issues/7")
        for raw in (issue(8), issue(7, pull_request={})):
            client.get = Mock(side_effect=[METADATA, raw])
            with self.assertRaises(GitHubError):
                client.issue(REPOSITORY, 7)
        client.get = Mock()
        with self.assertRaises(ValueError):
            client.issue(REPOSITORY, True)
        client.get.assert_not_called()

    def test_comments_are_an_earliest_bounded_sample_with_count_and_truncation_checks(self):
        client = GitHubClient()
        client.get = Mock(side_effect=[METADATA, issue(7, comments=20)])
        client.get_list = Mock(return_value=[comment(identity) for identity in range(1, 7)])
        sampled = client.issue_comments(REPOSITORY, 7)
        self.assertEqual(sampled["returned"], 5)
        self.assertFalse(sampled["complete"])
        self.assertEqual(sampled["sample"], "earliest")
        self.assertEqual(client.get_list.call_args.args[1], {"per_page": 6, "page": 1})
        client.get = Mock(return_value=METADATA)
        client.get_list = Mock(return_value=[comment(1), comment(2)])
        complete = client.issue_comments(REPOSITORY, 7, comments_total=2)
        self.assertTrue(complete["complete"])
        self.assertEqual(set(complete["comments"][0]), {"url", "body", "updated_at", "body_truncated"})
        client.get_list = Mock(return_value=[comment(1, body="x" * 1501)])
        truncated = client.issue_comments(REPOSITORY, 7, comments_total=1)
        self.assertEqual(len(truncated["comments"][0]["body"]), 1500)
        self.assertTrue(truncated["comments"][0]["body_truncated"])
        self.assertFalse(truncated["complete"])
        client.get_list.reset_mock()
        self.assertTrue(client.issue_comments(REPOSITORY, 7, limit=0, comments_total=0)["complete"])
        client.get_list.assert_not_called()

    def test_comments_reject_unsafe_urls_and_bad_types_before_exposing_context(self):
        client = GitHubClient()
        client.get = Mock(return_value=METADATA)
        for raw in (comment(1, html_url="https://github.com/owner/example/issues/8#issuecomment-1"),
                    comment(1, html_url="https://evil.test/secret"), comment(True), comment(1, body=False),
                    comment(1, updated_at=None)):
            client.get_list = Mock(return_value=[raw])
            with self.assertRaises(GitHubError):
                client.issue_comments(REPOSITORY, 7, comments_total=1)
        client.get = Mock()
        for limit in (-1, True, 101):
            with self.assertRaises(ValueError):
                client.issue_comments(REPOSITORY, 7, limit)
        client.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
