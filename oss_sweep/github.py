"""Bounded, read-only GitHub access. Never executes repository contents."""

import base64
from datetime import date, datetime
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
ISSUE_PAGE_SIZE = 100
MAX_ISSUE_PAGES = 100
REPOSITORY_PAGE_SIZE = 100
MAX_STARRED_PAGES = 20
STAR_MEDIA_TYPE = "application/vnd.github.star+json"
PULL_REQUEST_PAGE_SIZE = 50
MAX_PULL_REQUEST_PAGES = 20
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_AGREEMENT_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]{0,9})(?:#issuecomment-([1-9][0-9]{0,19}))?")


class GitHubError(RuntimeError):
    pass


class DesignAgreementError(ValueError):
    """The linked issue or comment does not record a maintainer's design agreement."""


class GitHubIssueReadError(GitHubError):
    """An individual issue could not be read in a verified public repository."""


class GitHubAccessError(GitHubError):
    """GitHub denied this request or asked the client to stop sending requests."""


class GitHubRateLimitError(GitHubAccessError):
    """GitHub has asked this client to stop making requests."""


def _retry_hint(headers):
    retry = headers.get("Retry-After")
    reset = headers.get("X-RateLimit-Reset")
    hint = f"; retry after {retry} seconds" if retry and retry.isdigit() else ""
    return hint + (f"; rate reset Unix time {reset}" if reset and reset.isdigit() else "")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


PR_REFERENCE_PAGE_SIZE = 25
MAX_PR_REFERENCE_PAGES = 3
MAX_ISSUE_PR_LOOKUPS = 5
MAX_ISSUE_PR_COMMENTS = 10
MAX_ISSUE_COMMIT_REFERENCES = 5
MAX_COMMIT_ASSOCIATED_PRS = 3
PR_TITLE_SCAN_LIMIT = 100
_ISSUE_TITLE_MENTION = re.compile(r"(?<![\w/#.-])#([1-9][0-9]{0,18})(?![\w-])")

_OPEN_PR_TITLES_QUERY = """
query($owner: String!, $name: String!, $limit: Int!) {
  repository(owner: $owner, name: $name) {
    isPrivate
    isArchived
    isDisabled
    pullRequests(first: $limit, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number state title url repository { nameWithOwner isPrivate } }
    }
  }
}
"""

_LINKED_PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $limit: Int!, $after: String,
      $commentLimit: Int!, $readComments: Boolean!, $commitLimit: Int!, $associatedPrLimit: Int!) {
  repository(owner: $owner, name: $name) {
    isPrivate
    isArchived
    isDisabled
    issue(number: $number) {
      url
      bodyHTML
      comments(last: $commentLimit) @include(if: $readComments) {
        nodes { author { login } bodyHTML isMinimized }
      }
      commitReferences: timelineItems(first: $commitLimit, itemTypes: [REFERENCED_EVENT])
        @include(if: $readComments) {
        nodes {
          ... on ReferencedEvent {
            isCrossRepository
            isDirectReference
            commitRepository { nameWithOwner isPrivate }
            commit {
              oid
              repository { nameWithOwner isPrivate }
              associatedPullRequests(first: $associatedPrLimit) {
                nodes {
                  number state url baseRefName mergedAt
                  repository { nameWithOwner isPrivate }
                }
              }
            }
          }
        }
      }
      closedByPullRequestsReferences(first: 1, includeClosedPrs: false) {
        nodes {
          number
          state
          url
          repository { nameWithOwner isPrivate }
        }
      }
      timelineItems(first: $limit, after: $after, itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          __typename
          ... on CrossReferencedEvent {
            isCrossRepository
            source {
              __typename
              ... on PullRequest {
                number
                state
                url
                title
                bodyHTML
                baseRefName
                mergedAt
                repository { nameWithOwner isPrivate }
              }
            }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class _BodyLinks(HTMLParser):
    """Visit visible links with their preceding text in the current block."""

    _negation = re.compile(r"(?:\b(?:no|not|never|without|cannot)|n['’]t)(?:\s+\w+){0,3}\s*$", re.IGNORECASE)
    _quoted = {"blockquote", "pre", "code", "del", "s", "strike"}
    _boundary = {"p", "div", "li", "br", "hr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.prefix = ""
        self.quoted = []

    def handle_starttag(self, tag, attrs):
        if tag in self._quoted:
            self.quoted.append(tag)
        if self.quoted or tag in self._boundary:
            self.prefix = ""
        elif tag == "a":
            self.visit_link(dict(attrs))

    def handle_endtag(self, tag):
        if self.quoted and self.quoted[-1] == tag:
            self.quoted.pop()
        if tag in self._boundary or tag == "a":
            self.prefix = ""

    def handle_data(self, data):
        if not self.quoted:
            self.prefix = (self.prefix + data)[-200:]


class _IssueWorkLink(_BodyLinks):
    """Recognize a claim attached to an issue link in the current PR description."""

    _action = (r"\b(?:fix(?:es|ed|ing| for)?|(?:re)?solv(?:e|es|ed|ing)|"
               r"address(?:es|ed|ing)?|clos(?:e|es|ed|ing)|implement(?:s|ed|ing)?)")
    _suffix = r"(?:(?:the\s+)?issue\s+)?$"
    _claim = re.compile(_action + r"\s+" + _suffix, re.IGNORECASE)
    _claim_with_colon = re.compile(_action + r"(?:\s*:\s*|\s+)" + _suffix, re.IGNORECASE)
    _title_action = re.compile(r"^" + _action + r"\b", re.IGNORECASE)
    _closing_list_start = re.compile(r"\s*(?:clos(?:e|es|ed)|fix(?:es|ed)?|resolv(?:e|es|ed))\s+", re.IGNORECASE)
    _closing_list_separator = re.compile(r"\s*,\s*")

    _headings = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self, issue_url, *, allow_colon=False, allow_related_checklist=False):
        super().__init__()
        self.issue_url = issue_url.casefold()
        self.issue_path = self.issue_url.rsplit("/", 1)[0] + "/"
        self.issue_label = "#" + issue_url.rsplit("/", 1)[1]
        self.claim = self._claim_with_colon if allow_colon else self._claim
        self.allow_related_checklist = allow_related_checklist
        self.related_section = False
        self.related_stage = None
        self.related_text = ""
        self.closing_list_can_start = False
        self.closing_list_contains_issue = None
        self.found = False

    def handle_starttag(self, tag, attrs):
        if tag in self._boundary or tag in self._quoted:
            self.closing_list_can_start = tag in self._boundary and not self.quoted
            self.closing_list_contains_issue = None
        if self.allow_related_checklist and not self.quoted:
            if tag in self._headings:
                self.related_section = False
                self.related_stage = None
            elif tag == "li" and self.related_section:
                self.related_stage = "checkbox"
                self.related_text = ""
            elif tag in self._boundary or tag in self._quoted:
                self.related_stage = None
            elif tag == "input" and self.related_stage is not None:
                fields = dict(attrs)
                if (self.related_stage == "checkbox" and not self.related_text.strip()
                        and fields.get("type") == "checkbox" and "checked" in fields
                        and "task-list-item-checkbox" in (fields.get("class") or "").split()):
                    self.related_stage = "prefix"
                    self.related_text = ""
                else:
                    self.related_stage = None
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self._boundary:
            if self.closing_list_contains_issue and self.prefix.strip() in {"", "."}:
                self.found = True
            self.closing_list_can_start = False
            self.closing_list_contains_issue = None
        if self.allow_related_checklist and not self.quoted:
            if tag in self._headings:
                heading = " ".join(self.prefix.casefold().split())
                self.related_section = heading in {"related issue", "related issues"}
            elif tag == "a" and self.related_stage == "link":
                self.related_stage = "suffix" if self.related_text.strip() == self.issue_label else None
                self.related_text = ""
            elif tag == "li":
                if self.related_stage == "suffix" and not self.related_text.strip(" \t\r\n."):
                    self.found = True
                self.related_stage = None
        super().handle_endtag(tag)

    def handle_data(self, data):
        if len(self.prefix) + len(data) > 200:
            self.closing_list_can_start = False
            self.closing_list_contains_issue = None
        if self.related_stage is not None:
            if len(self.related_text) + len(data) > 200:
                self.related_stage = None
            else:
                self.related_text += data
        super().handle_data(data)

    @classmethod
    def title_claims_issue(cls, title, issue_number):
        if not isinstance(title, str) or len(title) > 256:
            return False
        title = title.strip()
        summary = title.removesuffix(f" (#{issue_number})")
        return (summary != title and cls._title_action.match(summary) is not None
                and cls._negation.search(summary) is None)

    def visit_link(self, attrs):
        href = (attrs.get("href") or "").casefold()
        matches_issue = href == self.issue_url
        self._visit_closing_list_link(attrs, href, matches_issue)
        if self.related_stage is not None:
            prefix = " ".join(self.related_text.casefold().split())
            related_link = self.related_stage == "prefix" and prefix == "related to" and matches_issue
            self.related_stage = "link" if related_link else None
            self.related_text = ""
        claim = self.claim.search(self.prefix)
        if matches_issue and claim and not self._negation.search(self.prefix[:claim.start()]):
            self.found = True

    def _visit_closing_list_link(self, attrs, href, matches_issue):
        # GitHub applies the closing keyword only to the first issue in this list.
        issue_link = (attrs.get("data-hovercard-type") == "issue"
                      and re.fullmatch(r"[1-9][0-9]{0,9}", href.removeprefix(self.issue_path)))
        if issue_link and self.closing_list_can_start and self._closing_list_start.fullmatch(self.prefix):
            self.closing_list_contains_issue = False
        elif (issue_link and self.closing_list_contains_issue is not None
              and self._closing_list_separator.fullmatch(self.prefix)):
            self.closing_list_contains_issue = self.closing_list_contains_issue or matches_issue
        else:
            self.closing_list_contains_issue = None
        self.closing_list_can_start = False


class _IssueReferenceLink(_BodyLinks):
    """Find a rendered issue link even when the surrounding text makes no claim."""

    def __init__(self, issue_url):
        super().__init__()
        self.issue_url = issue_url.casefold()
        self.found = False

    def visit_link(self, attrs):
        if (attrs.get("href") or "").casefold() == self.issue_url:
            self.found = True


class _IssuePullRequests(_BodyLinks):
    """Collect rendered same-repository PR links and their accompanying claims."""

    _claim = re.compile(
        r"\b(?:(?:fix|patch|solution)\s+(?:(?:is|was)\s+)?"
        r"(?:proposed|implemented|available)\s+in|(?:fixed|resolved|addressed)\s+(?:in|by))\s*$",
        re.IGNORECASE,
    )

    _announcement = re.compile(
        r"^\s*(?:(?:(?:the|my)\s+)?(?:pr|pull\s+request)\s+is\s+(?:up|open)"
        r"|I\s+(?:opened|submitted)\s+(?:(?:a|the|my)\s+)?(?:pr|pull\s+request))\s*:?\s*$",
        re.IGNORECASE,
    )

    _not_claim = re.compile(
        r"\b(?:no\s+(?:fix|patch|solution)\s+(?:(?:is|was)\s+)?(?:proposed|implemented|available)\s+in"
        r"|(?:not|never)\s+(?:fix(?:es|ed)?|address(?:es|ed)?|resolv(?:e|es|ed))"
        r"(?:\s+(?:in|by))?)\s*$", re.IGNORECASE,
    )

    def __init__(self, repo, *, from_comment=False):
        super().__init__()
        self.from_comment = from_comment
        self.url = re.compile(rf"https://github\.com/{re.escape(repo)}/pull/([1-9][0-9]{{0,9}})", re.IGNORECASE)
        self.references = {}
        self.comment_references = {}
        self.pending_announcement = None
        self.announcement_link_closed = False

    def handle_endtag(self, tag):
        if self.pending_announcement is not None:
            if tag == "a":
                self.announcement_link_closed = True
            elif tag in self._boundary:
                if self.announcement_link_closed:
                    self._record(self.pending_announcement, True)
                self.pending_announcement = None
        super().handle_endtag(tag)

    def handle_data(self, data):
        if (self.pending_announcement is not None and self.announcement_link_closed
                and data.strip(" \t\n\r.!")):
            self.pending_announcement = None
        super().handle_data(data)

    def visit_link(self, attrs):
        self.pending_announcement = None
        self.announcement_link_closed = False
        if attrs.get("data-hovercard-type") != "pull_request" or self._not_claim.search(self.prefix):
            return
        matched = self.url.fullmatch(attrs.get("href") or "")
        if not matched:
            return
        number = int(matched[1])
        if number > 2**31 - 1:
            return
        claim = self._claim.search(self.prefix)
        proposed = bool(claim and not self._negation.search(self.prefix[:claim.start()]))
        if self.from_comment:
            if (not claim or proposed) and len(self.comment_references) < MAX_ISSUE_PR_LOOKUPS:
                self.comment_references[number] = None
            if self._announcement.fullmatch(self.prefix) or self._claim.fullmatch(self.prefix.strip()):
                self.pending_announcement = number
            return
        self._record(number, proposed)

    def _record(self, number, proposed):
        self.references[number] = proposed or self.references.get(number, False)
        if len(self.references) > MAX_ISSUE_PR_LOOKUPS:
            source = "Issue comment" if self.from_comment else "Issue description"
            raise GitHubError(f"{source} exceeds the pull request lookup limit; inspect its links manually")


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo):
        raise ValueError("Repository must be owner/name")
    if repo.split("/")[1] in (".", ".."):
        raise ValueError("Invalid repository name")
    return repo


def agreement_comment(url, repo: str, number: int) -> int | None:
    """Return the comment ID of a link to an issue comment, or None for a link to the issue itself."""
    match = _AGREEMENT_URL.fullmatch(url) if isinstance(url, str) else None
    if not match or match[1].casefold() != repo.casefold() or int(match[2]) != number:
        raise DesignAgreementError(
            f"Link the design agreement to https://github.com/{repo}/issues/{number} or one of its comments")
    return int(match[3]) if match[3] else None


def validate_base_branch(branch: str) -> str:
    if (not isinstance(branch, str) or not 1 <= len(branch) <= 255
            or branch.startswith("-") or branch.endswith(".") or branch == "@"
            or ".." in branch or "@{" in branch
            or any(ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in branch)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
        raise ValueError("Base branch must be a Git branch name, such as dev or release/next")
    try:
        branch.encode("utf-8")
    except UnicodeError:
        raise ValueError("Base branch must be valid UTF-8") from None
    return branch


def _sha(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{40}", value) is not None


def _has_next_link(link):
    """Read GitHub's comma-separated pagination links without following URLs."""
    if link is None:
        return False
    relations = set()
    for segment in re.split(r",(?=[ \t]*<)", link):
        match = re.fullmatch(r'[ \t]*<[^<>\s]+>[ \t]*;[ \t]*rel="(first|prev|next|last)"[ \t]*', segment)
        if not match or match[1] in relations:
            raise GitHubError("Malformed GitHub pagination header")
        relations.add(match[1])
    return "next" in relations


def _flags(metadata):
    names = ("private", "archived", "disabled", "fork")
    if any(type(metadata.get(name, False)) is not bool for name in names):
        raise GitHubError("Malformed repository visibility flags")
    return {name: metadata.get(name, False) for name in names}


def _repository_candidate(repo):
    if not isinstance(repo, dict):
        raise GitHubError("Malformed repository listing entry")
    if any(_flags(repo).values()):
        return None
    try:
        name = validate_repo(repo.get("full_name"))
    except ValueError:
        raise GitHubError("Malformed repository name in listing") from None
    url, stars, license_data = repo.get("html_url"), repo.get("stargazers_count", 0), repo.get("license")
    if not isinstance(url, str) or url.lower() != f"https://github.com/{name}".lower():
        raise GitHubError("Malformed repository URL in listing")
    if type(stars) is not int or stars < 0:
        raise GitHubError("Malformed repository star count")
    if license_data is not None and not isinstance(license_data, dict):
        raise GitHubError("Malformed repository license metadata")
    license_id = (license_data or {}).get("spdx_id")
    if license_id is not None and not isinstance(license_id, str):
        raise GitHubError("Malformed repository license identifier")
    if any(repo.get(key) is not None and not isinstance(repo[key], str)
           for key in ("description", "language", "pushed_at")):
        raise GitHubError("Malformed repository descriptive metadata")
    return {"repository": name, "url": url, "description": repo.get("description"), "stars": stars,
            "language": repo.get("language"), "pushed_at": repo.get("pushed_at"), "license": license_id}


def _integer(value, name, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def _public_pull_request_url(pr):
    if pr["repository"]["isPrivate"] is not False:
        raise ValueError
    repository = validate_repo(pr["repository"]["nameWithOwner"])
    number = _integer(pr["number"], "Pull request number", 1)
    url = f"https://github.com/{repository}/pull/{number}"
    if pr["url"].casefold() != url.casefold():
        raise ValueError
    return url


def _timeline_pull_request_summary(pr, url):
    reference = {"state": pr["state"], "url": url}
    if pr["state"] == "MERGED":
        base, truncated = _issue_text(pr["baseRefName"], "pull request base branch", 255)
        if not base or truncated:
            raise ValueError
        reference.update(base_branch=base, merged_at=_issue_date(pr["mergedAt"], "pull request merge timestamp"))
    return reference


_ANSI_SGR = re.compile(r"\x1b\[[0-9;:]*m")


def _issue_text(value, name, maximum, *, multiline=False):
    if isinstance(value, str) and multiline:
        # Pasted console logs can contain Select Graphic Rendition styling.
        value = _ANSI_SGR.sub("", value)
    if not isinstance(value, str) or any(ord(char) < 32 and (not multiline or char not in "\n\r\t") or ord(char) == 127 for char in value):
        raise GitHubError(f"Malformed {name} text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise GitHubError(f"Malformed {name} text") from None
    return value[:maximum], len(value) > maximum


def _issue_date(value, name="issue timestamp"):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise GitHubError(f"Malformed {name}")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise GitHubError(f"Malformed {name}") from None
    return value


def _issue_assignees(raw):
    if not isinstance(raw, list):
        return None
    logins = []
    for assignee in raw[:10]:
        login = assignee.get("login") if isinstance(assignee, dict) else None
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?", login):
            return None
        logins.append(login)
    return {"logins": logins, "total": len(raw)}


def _normalized_issue(repository, item):
    if not isinstance(item, dict) or "pull_request" in item:
        raise GitHubError("Expected an issue, not a pull request or other item")
    try:
        number = _integer(item.get("number"), "Issue number", 1)
        comments = _integer(item.get("comments"), "Issue comment count")
    except ValueError:
        raise GitHubError("Malformed issue number or comment count") from None
    url = f"https://github.com/{repository}/issues/{number}"
    if not isinstance(item.get("html_url"), str) or item["html_url"].casefold() != url.casefold():
        raise GitHubError("Issue URL does not match the requested repository and number")
    if item.get("state") not in ("open", "closed"):
        raise GitHubError("Malformed issue state")
    title, title_truncated = _issue_text(item.get("title"), "issue title", 256)
    if not title.strip():
        raise GitHubError("Issue title must not be empty")
    raw_body = item.get("body")
    body, body_truncated = _issue_text("" if raw_body is None else raw_body, "issue body", 6000, multiline=True)
    raw_labels = item.get("labels", [])
    if not isinstance(raw_labels, list):
        raise GitHubError("Malformed issue labels")
    labels, labels_truncated = [], len(raw_labels) > 30
    for label in raw_labels[:30]:
        name = label.get("name") if isinstance(label, dict) else label
        name, truncated = _issue_text(name, "issue label", 100)
        if not name:
            raise GitHubError("Issue label must not be empty")
        labels.append(name)
        labels_truncated |= truncated
    result = {"number": number, "url": url, "title": title, "body": body,
              "state": item["state"], "labels": labels, "updated_at": _issue_date(item.get("updated_at")),
              "body_truncated": body_truncated, "comments_total": comments,
              "title_truncated": title_truncated, "labels_truncated": labels_truncated,
              "assignees": _issue_assignees(item.get("assignees"))}
    if "created_at" in item:
        result["created_at"] = _issue_date(item["created_at"])
    return result


def _normalized_comment(repository, number, item):
    if not isinstance(item, dict):
        raise GitHubError("Malformed issue comment")
    try:
        identity = _integer(item.get("id"), "Comment ID", 1)
    except ValueError:
        raise GitHubError("Malformed issue comment ID") from None
    url = f"https://github.com/{repository}/issues/{number}#issuecomment-{identity}"
    if not isinstance(item.get("html_url"), str) or item["html_url"].casefold() != url.casefold():
        raise GitHubError("Comment URL does not match the requested issue")
    raw_body = item.get("body")
    body, truncated = _issue_text("" if raw_body is None else raw_body, "issue comment body", 1500, multiline=True)
    return {"url": url, "body": body, "updated_at": _issue_date(item.get("updated_at")),
            "body_truncated": truncated}


def _enumeration_error(error):
    message = str(error)
    if re.fullmatch(r"GitHub returned HTTP [0-9]{3}(?:; retry after [0-9]+ seconds)?(?:; rate reset Unix time [0-9]+)?; no retry was made", message):
        return message
    return "GitHub issue enumeration stopped; resume from the returned cursor with matching filters."


class GitHubClient:
    def __init__(self):
        self._opener = build_opener(_NoRedirect())

    def _request_json(self, path: str, params: dict | None = None, *, payload: dict | None = None, with_link=False,
                      accept="application/vnd.github+json"):
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError("Invalid API path")
        url = "https://api.github.com" + path
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": accept, "User-Agent": "oss-sweep/0.1",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token_name = "GITHUB_TOKEN"
        token = os.environ.get(token_name)
        if not token:
            token_name = "GH_TOKEN"
            token = os.environ.get(token_name)
        request_data = None
        if payload is not None:
            if not token:
                raise GitHubError("Set GITHUB_TOKEN or GH_TOKEN to check GitHub's issue pull request links")
            headers["Content-Type"] = "application/json"
            request_data = json.dumps(payload).encode("utf-8")
        if token:
            if any(char.isspace() or not 33 <= ord(char) <= 126 for char in token):
                raise GitHubError(f"{token_name} contains invalid characters")
            headers["Authorization"] = f"Bearer {token}"
        try:
            with self._opener.open(Request(url, data=request_data, headers=headers), timeout=30) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
                response_headers = getattr(response, "headers", None) or {}
        except HTTPError as error:
            response_headers = error.headers or {}
            error.close()
            if error.code == 301 and request_data is None and path.startswith("/repos/") and path.count("/") == 3:
                raise GitHubError(
                    "GitHub redirected the repository lookup. Use the repository's current owner/name on GitHub and try again."
                ) from None
            message = f"GitHub returned HTTP {error.code}{_retry_hint(response_headers)}; no retry was made"
            if error.code == 429 or (
                error.code == 403
                and (response_headers.get("Retry-After") or response_headers.get("X-RateLimit-Remaining") == "0")
            ):
                raise GitHubRateLimitError(message) from None
            if error.code == 403:
                raise GitHubAccessError(message) from None
            raise GitHubError(message) from None
        except (URLError, OSError, TimeoutError, HTTPException):
            raise GitHubError("GitHub request failed; no retry was made") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise GitHubError("GitHub response exceeded the size limit")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            raise GitHubError("GitHub returned invalid JSON") from None
        # Decoder recursion behavior differs across supported Python versions.
        # Bound container depth explicitly rather than depending on that limit.
        pending = [(result, 0)]
        while pending:
            value, depth = pending.pop()
            if depth >= 64:
                raise GitHubError("GitHub response exceeded the JSON nesting limit")
            children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
            pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
        errors = result.get("errors") if payload is not None and isinstance(result, dict) else None
        if isinstance(errors, list) and errors and (
            response_headers.get("X-RateLimit-Remaining") == "0"
            or response_headers.get("Retry-After")
            or any(
                isinstance(error, dict) and (
                    error.get("type") == "RATE_LIMITED"
                    or isinstance(error.get("extensions"), dict) and error["extensions"].get("code") == "RATE_LIMITED"
                )
                for error in errors
            )
        ):
            hint = _retry_hint(response_headers)
            raise GitHubRateLimitError(f"GitHub GraphQL rate limit reached{hint}; no retry was made")
        return (result, response_headers.get("Link")) if with_link else result

    def get(self, path: str, params: dict | None = None) -> dict:
        result = self._request_json(path, params)
        if not isinstance(result, dict):
            raise GitHubError("Expected a GitHub JSON object")
        return result

    def get_list(self, path: str, params: dict | None = None, *, accept="application/vnd.github+json") -> list:
        """Read a REST array without changing get()'s object-only contract."""
        result = self._request_json(path, params, accept=accept)
        if not isinstance(result, list):
            raise GitHubError("Expected a GitHub JSON array")
        return result

    def get_with_link(self, path: str, params: dict | None = None):
        """Read a REST page and its pagination header."""
        return self._request_json(path, params, with_link=True)

    def _active_public_repo(self, repo):
        validate_repo(repo)
        metadata = self.get(f"/repos/{repo}")
        if not isinstance(metadata, dict):
            raise GitHubError("Malformed repository metadata")
        if any(type(metadata.get(key)) is not bool for key in ("private", "archived", "disabled")):
            raise GitHubError("Repository visibility and activity must be established before reading issues")
        flags = _flags(metadata)
        if flags["private"] or flags["archived"] or flags["disabled"]:
            raise GitHubError("Only active public repositories are supported")
        name = metadata.get("full_name", repo)
        if not isinstance(name, str) or name.casefold() != repo.casefold():
            raise GitHubError("Repository metadata does not match the requested repository")
        return metadata

    def issues(self, repo: str, *, state="open", labels=(), limit=50,
               start_page=1, start_offset=0, max_pages=MAX_ISSUE_PAGES,
               on_page=None, newest_first=False) -> dict:
        """Enumerate REST issues with exact limits and raw-page resume cursors.

        Pages contain 100 raw entries, including skipped pull requests.
        on_page(batch, checkpoint) runs after each consumed page/partial page.
        Caller exceptions propagate; previously committed checkpoints survive.
        """
        validate_repo(repo)
        if state not in ("open", "closed", "all"):
            raise ValueError("Issue state must be open, closed, or all")
        if not isinstance(labels, (tuple, list)) or len(labels) > 30:
            raise ValueError("Issue labels must be an array of at most 30 names")
        selected_labels = []
        for label in labels:
            if not isinstance(label, str) or not 1 <= len(label) <= 100 or "," in label or any(ord(char) < 32 or ord(char) == 127 for char in label):
                raise ValueError("Issue label filters need nonempty names without commas or controls")
            try:
                label.encode("utf-8")
            except UnicodeError:
                raise ValueError("Issue labels need valid Unicode names") from None
            if label not in selected_labels:
                selected_labels.append(label)
        if limit is not None:
            _integer(limit, "Issue limit", 1, 10000)
        _integer(start_page, "Starting issue page", 1, 1000000)
        _integer(start_offset, "Starting issue offset", 0, ISSUE_PAGE_SIZE - 1)
        _integer(max_pages, "Issue page allowance", 1, MAX_ISSUE_PAGES)
        if on_page is not None and not callable(on_page):
            raise ValueError("on_page must be callable")
        self._active_public_repo(repo)
        result, seen, scanned, pages = [], set(), 0, 0
        page, offset, complete, failure = start_page, start_offset, False, None
        rate_limited = False
        while pages < max_pages:
            params = {"state": state, "sort": "created", "direction": "desc" if newest_first else "asc",
                      "per_page": ISSUE_PAGE_SIZE, "page": page}
            if selected_labels:
                params["labels"] = ",".join(selected_labels)
            try:
                items = self.get_list(f"/repos/{repo}/issues", params)
                if not isinstance(items, list) or len(items) > ISSUE_PAGE_SIZE:
                    raise GitHubError("Malformed or oversized issue response page")
                if offset > len(items):
                    raise GitHubError("Issue cursor is outside the returned page")
            except GitHubRateLimitError as error:
                if not pages:
                    raise
                failure = _enumeration_error(error)
                rate_limited = True
                break
            except GitHubError as error:
                failure = _enumeration_error(error)
                if not pages:
                    raise GitHubError(failure) from None
                break
            pages += 1
            batch = []
            try:
                while offset < len(items):
                    item = items[offset]
                    if not isinstance(item, dict):
                        raise GitHubError("Malformed issue list entry")
                    normalized = _normalized_issue(repo, item) if "pull_request" not in item else None
                    offset += 1
                    scanned += 1
                    if normalized is not None and normalized["number"] not in seen:
                        result.append(normalized)
                        batch.append(normalized)
                        seen.add(normalized["number"])
                    if limit is not None and len(result) >= limit:
                        break
            except GitHubError as error:
                failure = _enumeration_error(error)
                if not scanned:
                    raise GitHubError(failure) from None
            if failure is None and offset == len(items):
                if len(items) < ISSUE_PAGE_SIZE:
                    complete = True
                else:
                    page, offset = page + 1, 0
            checkpoint = {"next_page": None if complete else page,
                          "next_offset": 0 if complete else offset, "complete": complete}
            if on_page is not None:
                on_page(batch, checkpoint)
            if failure or complete or limit is not None and len(result) >= limit:
                break
        coverage = ("Repository issues via REST pagination, without the Search API's 1,000-result cap. "
                    "Pull requests are excluded; scanned counts consumed raw entries. Complete means the "
                    "requested page range was exhausted. This is a live view: keep filters fixed, deduplicate "
                    "by issue number, and recheck when pages change. Bodies are limited to 6,000 characters, "
                    "titles to 256, and labels to 30 names of at most 100 characters.")
        response = {"repository": repo, "state": state, "labels": selected_labels, "issues": result,
                    "returned": len(result), "scanned": scanned, "pages": pages,
                    "start_page": start_page, "start_offset": start_offset,
                    "next_page": None if complete else page, "next_offset": 0 if complete else offset,
                    "complete": complete, "coverage": coverage}
        if failure:
            response["error"] = failure
        if rate_limited:
            response["rate_limited"] = True
        return response

    def issue(self, repo: str, number: int) -> dict:
        validate_repo(repo)
        _integer(number, "Issue number", 1)
        self._active_public_repo(repo)
        try:
            result = _normalized_issue(repo, self.get(f"/repos/{repo}/issues/{number}"))
            if result["number"] != number:
                raise GitHubError("Issue response does not match the requested number")
        except GitHubAccessError:
            raise
        except GitHubError as error:
            raise GitHubIssueReadError(str(error)) from error
        return result

    def viewer_login(self) -> str:
        """Return the login of the account whose token authenticates requests."""
        if not (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")):
            raise GitHubError("Set GITHUB_TOKEN or GH_TOKEN for the publishing account")
        login = self.get("/user").get("login")
        if not isinstance(login, str) or not login:
            raise GitHubError("GitHub returned no login for the token")
        return login

    def design_agreement(self, repo: str, number: int, url: str, publisher: str) -> dict:
        """Confirm that a maintainer other than the publisher wrote the linked issue or comment."""
        validate_repo(repo)
        _integer(number, "Issue number", 1)
        if not isinstance(publisher, str) or not publisher.strip():
            raise ValueError("Name the GitHub account that will open the pull request")
        comment = agreement_comment(url, repo, number)
        path = f"/repos/{repo}/issues/{number}" if comment is None else f"/repos/{repo}/issues/comments/{comment}"
        item = self.get(path)
        if not isinstance(item.get("html_url"), str) or item["html_url"].casefold() != url.casefold():
            raise DesignAgreementError("The design agreement must be the linked issue or one of its comments")
        user = item.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or not login or user.get("type") != "User":
            raise DesignAgreementError("A person must record the design agreement")
        association = item.get("author_association")
        if association not in MAINTAINER_ASSOCIATIONS:
            raise DesignAgreementError(
                f"GitHub reports {login} as {association} on {repo}. "
                "Only an owner, member or collaborator of the repository can agree on a design")
        if login.casefold() == publisher.strip().casefold():
            raise DesignAgreementError("The account that opens the pull request cannot agree on its own design")
        return {"url": url, "author": login, "association": association}

    def search_pull_requests(self, repo: str, phrase: str, *, limit=20, page=1) -> dict:
        """Find indexed public PRs that mention an explicit phrase in their title or body."""
        validate_repo(repo)
        _integer(limit, "Pull requests per page", 1, 50)
        _integer(page, "Search page", 1, (1000 + limit - 1) // limit)
        phrase, shortened = _issue_text(phrase, "search phrase", 180)
        if shortened or not phrase.strip() or '"' in phrase or "\\" in phrase:
            raise ValueError("Use a search phrase with 1 to 180 characters and no double quotes or backslashes")
        phrase = phrase.strip()
        self._active_public_repo(repo)
        data, link = self.get_with_link("/search/issues", {
            "q": f'repo:{repo} is:pr in:title,body "{phrase}"', "per_page": limit, "page": page,
        })
        if not isinstance(data, dict):
            raise GitHubError("Malformed GitHub pull request search response")
        total, incomplete, items = data.get("total_count"), data.get("incomplete_results"), data.get("items")
        if type(total) is not int or total < 0 or type(incomplete) is not bool:
            raise GitHubError("Malformed GitHub pull request search counts")
        if not isinstance(items, list) or len(items) > limit:
            raise GitHubError("Malformed or oversized GitHub pull request search page")

        matches = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("pull_request"), dict):
                raise GitHubError("Expected a pull request in GitHub search results")
            number = _integer(item.get("number"), "Pull request number", 1)
            url = f"https://github.com/{repo}/pull/{number}"
            html_url, state = item.get("html_url"), item.get("state")
            merged_at = item["pull_request"].get("merged_at")
            if (not isinstance(html_url, str) or html_url.casefold() != url.casefold()
                    or state not in ("open", "closed") or number in matches
                    or (merged_at is not None and state != "closed")):
                raise GitHubError("GitHub returned an invalid or repeated pull request")
            title, title_truncated = _issue_text(item.get("title"), "pull request title", 256)
            matches[number] = {
                "number": number, "title": title, "title_truncated": title_truncated,
                "url": html_url, "state": "merged" if merged_at is not None else state,
                "merged_at": None if merged_at is None else _issue_date(merged_at),
            }
        more = _has_next_link(link) or total > (page - 1) * limit + len(matches)
        return {
            "status": "pr_search_checked", "repository": repo, "phrase": phrase, "pull_requests": list(matches.values()),
            "page": page, "next_page": page + 1 if more and page * limit < 1000 else None,
            "total_matches": total, "incomplete_results": incomplete,
            "complete": page == 1 and not incomplete and not more and total == len(matches),
            "coverage": "GitHub indexes PR titles and descriptions, and its results can lag changes. Inspect each candidate before treating it as an existing fix.",
        }

    def open_linked_pull_request(self, repo: str, number: int) -> str | None:
        """Return an open closing PR or a verified same-repository work reference."""
        open_pr, _ = self.linked_work_pull_requests(repo, number)
        return open_pr

    def linked_work_pull_requests(self, repo: str, number: int) -> tuple[str | None, dict | None]:
        """Find an open claim or the newest merged timeline claim."""
        open_pr, merged, _ = self.issue_pull_request_links(repo, number)
        return open_pr, merged

    def open_pull_request_title_references(self, repo: str) -> dict[int, list[dict]]:
        """Index issue mentions from a bounded page of open PR titles for manual review."""
        owner, name = validate_repo(repo).split("/")
        result = self._request_json("/graphql", payload={
            "query": _OPEN_PR_TITLES_QUERY,
            "variables": {"owner": owner, "name": name, "limit": PR_TITLE_SCAN_LIMIT},
        })
        references = {}
        try:
            if result.get("errors"):
                raise ValueError
            repository = result["data"]["repository"]
            if any(repository[key] is not False for key in ("isPrivate", "isArchived", "isDisabled")):
                raise ValueError
            pulls = repository["pullRequests"]["nodes"]
            if not isinstance(pulls, list) or len(pulls) > PR_TITLE_SCAN_LIMIT:
                raise ValueError
            for pr in pulls:
                if pr["state"] != "OPEN" or pr["repository"]["nameWithOwner"].casefold() != repo.casefold():
                    raise ValueError
                url = _public_pull_request_url(pr)
                title, truncated = _issue_text(pr["title"], "pull request title", 512)
                if truncated:
                    raise ValueError
                reference = {"url": url, "state": "OPEN", "source": "title"}
                for mention in dict.fromkeys(_ISSUE_TITLE_MENTION.findall(title)):
                    references.setdefault(int(mention), {})[url.casefold()] = reference
        except (AttributeError, GitHubError, KeyError, TypeError, ValueError):
            raise GitHubError("GitHub did not provide verifiable public pull request titles") from None
        return {number: list(matches.values()) for number, matches in references.items()}

    def issue_pull_request_links(self, repo: str, number: int) -> tuple[str | None, dict | None, list[dict]]:
        """Return work claims or visible references for manual review."""
        owner, name = validate_repo(repo).split("/")
        _integer(number, "Issue number", 1, 2**31 - 1)
        issue_url = f"https://github.com/{repo}/issues/{number}"
        after, seen_cursors = None, set()
        merged = None
        references = {}
        checked, comment_references = {}, {}
        commit_references = None
        for _ in range(MAX_PR_REFERENCE_PAGES):
            result = self._request_json("/graphql", payload={
                "query": _LINKED_PR_QUERY,
                "variables": {"owner": owner, "name": name, "number": number,
                              "limit": PR_REFERENCE_PAGE_SIZE, "after": after,
                              "commentLimit": MAX_ISSUE_PR_COMMENTS, "readComments": after is None,
                              "commitLimit": MAX_ISSUE_COMMIT_REFERENCES,
                              "associatedPrLimit": MAX_COMMIT_ASSOCIATED_PRS},
            })
            if not isinstance(result, dict):
                raise GitHubError("GitHub could not verify the issue's pull request links")
            errors = result.get("errors")
            if errors and (not isinstance(errors, list) or any(
                not isinstance(error, dict)
                or not isinstance(error.get("path"), list)
                or error["path"][:3] != ["repository", "issue", "commitReferences"]
                for error in errors
            )):
                raise GitHubError("GitHub could not verify the issue's pull request links")
            try:
                repository = result["data"]["repository"]
                if any(repository[key] is not False for key in ("isPrivate", "isArchived", "isDisabled")):
                    raise ValueError
                issue = repository["issue"]
                if issue["url"].casefold() != issue_url.casefold():
                    raise ValueError
                closing = issue["closedByPullRequestsReferences"]["nodes"]
                if not isinstance(closing, list) or len(closing) > 1:
                    raise ValueError
                if closing:
                    if closing[0]["state"] != "OPEN":
                        raise ValueError
                    return _public_pull_request_url(closing[0]), None, []
                timeline = issue["timelineItems"]
                nodes = timeline["nodes"]
                if not isinstance(nodes, list) or len(nodes) > PR_REFERENCE_PAGE_SIZE:
                    raise ValueError
                for event in nodes:
                    linked_pr = self._linked_timeline_pull_request(event, repo, issue_url, references)
                    if linked_pr is None:
                        continue
                    if linked_pr["state"] == "OPEN":
                        return linked_pr["url"], None, []
                    if merged is None or linked_pr["merged_at"] > merged["merged_at"]:
                        merged = linked_pr
                if after is None:
                    if not errors:
                        commit_references = issue.get("commitReferences")
                    linked_url = self._open_issue_pull_request(repo, issue, references, checked, comment_references)
                    if linked_url:
                        return linked_url, None, []
                page = timeline["pageInfo"]
                if page["hasNextPage"] is False:
                    if merged:
                        return None, merged, []
                    self._add_issue_comment_references(repo, references, checked, comment_references)
                    self._add_issue_commit_references(repo, references, commit_references)
                    return None, None, list(references.values())
                after = page["endCursor"]
                if page["hasNextPage"] is not True or not isinstance(after, str) or not 0 < len(after) <= 500:
                    raise ValueError
                if after in seen_cursors:
                    raise ValueError
                seen_cursors.add(after)
            except (AssertionError, AttributeError, KeyError, TypeError, ValueError):
                raise GitHubError("GitHub did not provide verifiable public pull request link data") from None
        raise GitHubError("GitHub pull request reference search reached its page limit; inspect open pull requests manually")

    def _open_issue_pull_request(self, repo, issue, references, checked, comment_references):
        """Collect description references and return an open work claim."""
        links = _IssuePullRequests(repo)
        links.feed(issue["bodyHTML"])
        links.close()
        for number, proposed in links.references.items():
            checked[number] = self._issue_reference_pull_request(repo, number)
            pr, _ = checked[number]
            if pr is None:
                continue
            if proposed and pr["state"] == "OPEN":
                return pr["url"]
            references.setdefault(pr["url"].casefold(), pr)
        for number, commenter in self._issue_comment_claims(repo, issue["comments"]["nodes"], comment_references):
            if number not in checked:
                if len(checked) >= MAX_ISSUE_PR_LOOKUPS:
                    raise GitHubError("Issue links exceed the pull request lookup limit; inspect them manually")
                checked[number] = self._issue_reference_pull_request(repo, number)
            pr, author = checked[number]
            if pr and pr["state"] == "OPEN" and author == commenter:
                return pr["url"]
        return None

    def _add_issue_comment_references(self, repo, references, checked, comment_references):
        for number in comment_references:
            if number not in checked:
                if len(checked) >= MAX_ISSUE_PR_LOOKUPS:
                    continue
                checked[number] = None, None
                try:
                    checked[number] = self._issue_reference_pull_request(repo, number)
                except GitHubRateLimitError:
                    raise
                except (AttributeError, GitHubError, KeyError, TypeError, ValueError):
                    continue
            pr, _ = checked[number]
            if pr:
                references.setdefault(pr["url"].casefold(), {**pr, "source": "comment"})

    @staticmethod
    def _add_issue_commit_references(repo, references, connection):
        """Report PR associations from direct references to commits in this repository."""
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        if not isinstance(nodes, list) or len(nodes) > MAX_ISSUE_COMMIT_REFERENCES:
            return
        for event in nodes:
            try:
                if event["isCrossRepository"] is not False or event["isDirectReference"] is not True:
                    continue
                commit = event["commit"]
                if not _sha(commit["oid"]):
                    continue
                repositories = (event["commitRepository"], commit["repository"])
                if any(item["isPrivate"] is not False or item["nameWithOwner"].casefold() != repo.casefold()
                       for item in repositories):
                    continue
                pulls = commit["associatedPullRequests"]["nodes"]
            except (AttributeError, KeyError, TypeError):
                continue
            if not isinstance(pulls, list) or len(pulls) > MAX_COMMIT_ASSOCIATED_PRS:
                continue
            for pr in pulls:
                try:
                    if (pr["state"] not in ("OPEN", "MERGED")
                            or pr["repository"]["nameWithOwner"].casefold() != repo.casefold()):
                        continue
                    url = _public_pull_request_url(pr)
                    reference = _timeline_pull_request_summary(pr, url)
                    references.setdefault(url.casefold(), {**reference, "source": "commit"})
                except (AttributeError, GitHubError, KeyError, TypeError, ValueError):
                    continue

    def _issue_reference_pull_request(self, repo, number):
        pr = self.get(f"/repos/{repo}/pulls/{number}")
        url = f"https://github.com/{repo}/pull/{number}"
        destination = pr["base"]["repo"]
        if (type(pr["number"]) is not int or pr["number"] != number
                or pr["html_url"].casefold() != url.casefold()
                or destination["full_name"].casefold() != repo.casefold()
                or destination["private"] is not False
                or pr["state"] not in ("open", "closed")):
            raise ValueError
        author = (pr["user"] or {}).get("login")
        result = None
        if pr["state"] == "open":
            result = {"url": url, "state": "OPEN"}
        elif pr.get("merged") is True:
            base, truncated = _issue_text(pr["base"]["ref"], "pull request base branch", 255)
            if not base or truncated:
                raise ValueError
            result = {"url": url, "state": "MERGED", "base_branch": base,
                      "merged_at": _issue_date(pr["merged_at"], "pull request merge timestamp")}
        return result, author.casefold() if isinstance(author, str) else None

    @staticmethod
    def _issue_comment_claims(repo, comments, references):
        if not isinstance(comments, list) or len(comments) > MAX_ISSUE_PR_COMMENTS:
            raise ValueError
        for comment in reversed(comments):
            minimized = comment["isMinimized"]
            if type(minimized) is not bool:
                raise ValueError
            if minimized:
                continue
            author = (comment["author"] or {}).get("login")
            if not isinstance(author, str) or not author:
                continue
            links = _IssuePullRequests(repo, from_comment=True)
            links.feed(comment["bodyHTML"])
            links.close()
            references.update(links.comment_references)
            for number in links.references:
                yield number, author.casefold()

    @staticmethod
    def _linked_timeline_pull_request(event, repo, issue_url, references):
        if event["__typename"] != "CrossReferencedEvent" or type(event["isCrossRepository"]) is not bool:
            raise ValueError
        cross_repository = event["isCrossRepository"]
        pr = event.get("source") if cross_repository else event["source"]
        if cross_repository and (not isinstance(pr, dict) or pr.get("__typename") != "PullRequest"
                                 or pr.get("state") not in ("OPEN", "MERGED")):
            return None
        if pr["__typename"] == "Issue":
            return None
        if pr["__typename"] != "PullRequest" or pr["state"] not in ("OPEN", "CLOSED", "MERGED"):
            raise ValueError
        state = pr["state"]
        try:
            url = _public_pull_request_url(pr)
            same_repository = pr["repository"]["nameWithOwner"].casefold() == repo.casefold()
            if same_repository == cross_repository or not isinstance(pr["bodyHTML"], str):
                raise ValueError
            claims_work = False
            if same_repository and state != "CLOSED":
                work_link = _IssueWorkLink(
                    issue_url, allow_colon=state == "MERGED", allow_related_checklist=state == "OPEN"
                )
                work_link.feed(pr["bodyHTML"])
                work_link.close()
                issue_number = issue_url.rsplit("/", 1)[1]
                claims_work = work_link.found or work_link.title_claims_issue(pr.get("title"), issue_number)
            if not claims_work:
                reference_link = _IssueReferenceLink(issue_url)
                reference_link.feed(pr["bodyHTML"])
                reference_link.close()
                if not reference_link.found:
                    return None
            linked = _timeline_pull_request_summary(pr, url)
            if claims_work:
                return linked
            if cross_repository:
                linked["source"] = "cross_repository"
            references.setdefault(url.casefold(), linked)
            return None
        except (AssertionError, AttributeError, GitHubError, KeyError, TypeError, ValueError):
            if state == "OPEN" and not cross_repository:
                raise
            return None

    def issue_comments(self, repo: str, number: int, limit=5, *, comments_total=None) -> dict:
        """Sample earliest comments, checking their count against known metadata."""
        validate_repo(repo)
        _integer(number, "Issue number", 1)
        _integer(limit, "Comment limit", 0, 100)
        if comments_total is None:
            comments_total = self.issue(repo, number)["comments_total"]
        else:
            _integer(comments_total, "Issue comment count")
            self._active_public_repo(repo)
        items, more_returned = [], False
        if limit:
            per_page = min(100, limit + 1)
            raw = self.get_list(f"/repos/{repo}/issues/{number}/comments",
                                {"per_page": per_page, "page": 1})
            if not isinstance(raw, list) or len(raw) > per_page:
                raise GitHubError("Malformed or oversized comment response page")
            items = [_normalized_comment(repo, number, item) for item in raw[:limit]]
            more_returned = len(raw) > limit
        complete = comments_total == len(items) and not more_returned and not any(item["body_truncated"] for item in items)
        return {"repository": repo, "number": number, "comments": items, "returned": len(items),
                "comments_total": comments_total, "complete": complete, "sample": "earliest",
                "coverage": "Earliest comments ordered by ascending ID; this is not the latest discussion. "
                            "Bodies are limited to 1,500 characters. Completeness requires the known issue "
                            "comment count to match the sample and no truncated bodies; concurrent changes may affect coverage."}

    def count_pull_requests(self, repo: str, author: str, day: date) -> int:
        """Count matching PRs created on a UTC day without relying on search indexing."""
        day_text = day.isoformat()
        return self._count_pull_requests(repo, author, f"{day_text}T00:00:00Z", f"{day_text}T23:59:59Z",
                                         "the UTC day")

    def count_pull_requests_since(self, repo: str, author: str, since: str, through: str) -> int:
        """Count matching PRs in an inclusive UTC timestamp window."""
        try:
            _issue_date(since)
            _issue_date(through)
        except GitHubError:
            raise ValueError("--since must be a UTC date (YYYY-MM-DD) or timestamp (YYYY-MM-DDTHH:MM:SSZ)") from None
        if since > through:
            raise ValueError("--since must not be later than the current UTC time")
        return self._count_pull_requests(repo, author, since, through, "the requested UTC window")

    def _count_pull_requests(self, repo, author, since, through, window):
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", author):
            raise ValueError("Pull request author must be a GitHub login")
        self._active_public_repo(repo)
        author = author.casefold()
        total = 0
        seen = set()
        previous_date = None
        for page in range(1, MAX_PULL_REQUEST_PAGES + 1):
            items, link = self._request_json(f"/repos/{repo}/pulls", {
                "state": "all", "sort": "created", "direction": "desc",
                "per_page": PULL_REQUEST_PAGE_SIZE, "page": page,
            }, with_link=True)
            if not isinstance(items, list) or len(items) > PULL_REQUEST_PAGE_SIZE:
                raise GitHubError("Malformed GitHub pull request page")
            more = _has_next_link(link)
            for item in items:
                if not isinstance(item, dict):
                    raise GitHubError("Malformed GitHub pull request")
                number = item.get("number")
                if type(number) is not int or number < 1:
                    raise GitHubError("Malformed GitHub pull request number")
                try:
                    created_at = _issue_date(item.get("created_at"))
                except GitHubError:
                    raise GitHubError("Malformed GitHub pull request timestamp") from None
                if number in seen or (previous_date is not None and created_at > previous_date):
                    raise GitHubError("Pull request listing changed during pagination. Run the limit check again.")
                previous_date = created_at
                seen.add(number)
                if created_at < since:
                    continue
                user = item.get("user")
                login = user.get("login") if isinstance(user, dict) else None
                if not isinstance(login, str) or not login:
                    raise GitHubError("Malformed GitHub pull request author")
                if created_at <= through and login.casefold() == author:
                    total += 1
            if not more or (previous_date is not None and previous_date < since):
                return total
        raise GitHubError(f"Pull request listing reached the page limit before covering {window}")

    def discover(self, query: str, limit: int = 30) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 256:
            raise ValueError("Search query must contain 1–256 characters")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Search limit must be between 1 and 1000")
        repos = []
        incomplete = False
        total = 0
        page = 1
        requests = 0
        scanned = 0
        seen = set()
        while len(repos) < limit and page <= 10:
            data = self.get("/search/repositories", {"q": query, "sort": "updated",
                            "order": "desc", "per_page": 100, "page": page})
            requests += 1
            total = data.get("total_count", 0)
            incomplete_page = data.get("incomplete_results", False)
            if type(total) is not int or total < 0 or type(incomplete_page) is not bool:
                raise GitHubError("Malformed search result counts")
            incomplete |= incomplete_page
            items = data.get("items", [])
            if not isinstance(items, list):
                raise GitHubError("Malformed search results")
            scanned += len(items)
            for repo in items:
                candidate = _repository_candidate(repo)
                if candidate is None or candidate["repository"].casefold() in seen:
                    continue
                seen.add(candidate["repository"].casefold())
                repos.append(candidate)
                if len(repos) == limit:
                    break
            if len(items) < 100 or page == 10:
                break
            page += 1
        return {"query": query, "total_matches": total, "incomplete_results": incomplete,
                "returned": len(repos), "search_cap": 1000, "repositories": repos,
                "search_requests": requests, "scanned_results": scanned,
                "coverage": "A bounded search, not a complete GitHub inventory. Results are sorted by update time."}

    def starred(self, login: str, limit=30, *, start_page=1, start_offset=0) -> dict:
        """List a user's active public non-forks, newest stars first."""
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
            raise ValueError("Starred repositories require a GitHub username")
        _integer(limit, "Starred repository limit", 1, 1000)
        _integer(start_page, "Starting starred repository page", 1, 1000000)
        _integer(start_offset, "Starting starred repository offset", 0, REPOSITORY_PAGE_SIZE - 1)
        repositories = {}
        scanned = 0
        next_cursor = None
        for page in range(start_page, start_page + MAX_STARRED_PAGES):
            items = self.get_list(f"/users/{login}/starred", {
                "sort": "created", "direction": "desc", "per_page": REPOSITORY_PAGE_SIZE, "page": page,
            })
            if len(items) > REPOSITORY_PAGE_SIZE:
                raise GitHubError("Oversized starred repositories page")
            offset = start_offset if page == start_page else 0
            for index, repo in enumerate(items[offset:], start=offset):
                scanned += 1
                if not isinstance(repo, dict) or any(type(repo.get(flag)) is not bool
                                                     for flag in ("private", "archived", "fork")):
                    raise GitHubError("Malformed starred repository visibility flags")
                candidate = _repository_candidate(repo)
                if candidate is not None:
                    repositories.setdefault(candidate["repository"].casefold(), candidate)
                if len(repositories) == limit:
                    if index + 1 < len(items):
                        next_cursor = {"page": page, "offset": index + 1}
                    elif len(items) == REPOSITORY_PAGE_SIZE:
                        next_cursor = {"page": page + 1, "offset": 0}
                    break
            if len(items) < REPOSITORY_PAGE_SIZE or len(repositories) == limit:
                break
        else:
            next_cursor = {"page": page + 1, "offset": 0}
        results = list(repositories.values())
        coverage = ("Visible public stars in reverse chronological order. Private, archived, disabled and forked "
                    "entries are excluded.")
        if start_page == 1 and start_offset == 0 and scanned == 0:
            coverage += " GitHub also returns an empty list for a hidden profile."
        if next_cursor:
            coverage += " Stopped at the result limit." if len(results) == limit else " Stopped at the page limit."
        return {"starred_by": login, "returned": len(results), "repositories": results,
                "pages_requested": page - start_page + 1, "scanned_results": scanned,
                "complete": next_cursor is None, "next_cursor": next_cursor, "coverage": coverage}

    def starred_since(self, login: str, start: str, *, seen=(), limit=30) -> dict:
        """List active public non-forks starred at or after ``start``, oldest first.

        ``seen`` names repositories already reported at exactly ``start``. GitHub
        records star times to the second, so several stars can share one time.
        """
        if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
            raise ValueError("Starred repositories require a GitHub username")
        try:
            _issue_date(start)
        except GitHubError:
            raise ValueError("--since must be a UTC date (YYYY-MM-DD) or timestamp (YYYY-MM-DDTHH:MM:SSZ)") from None
        _integer(limit, "Starred repository limit", 1, 1000)
        seen = {name.casefold() for name in seen}
        found, scanned, previous, reached = {}, 0, None, False
        for page in range(1, MAX_STARRED_PAGES + 1):
            items = self.get_list(f"/users/{login}/starred", {
                "sort": "created", "direction": "desc", "per_page": REPOSITORY_PAGE_SIZE, "page": page,
            }, accept=STAR_MEDIA_TYPE)
            if len(items) > REPOSITORY_PAGE_SIZE:
                raise GitHubError("Oversized starred repositories page")
            for item in items:
                repo = item.get("repo") if isinstance(item, dict) else None
                if not isinstance(repo, dict) or any(type(repo.get(flag)) is not bool
                                                     for flag in ("private", "archived", "fork")):
                    raise GitHubError("Malformed starred repository entry")
                starred_at = _issue_date(item.get("starred_at"), "star timestamp")
                if previous is not None and starred_at > previous:
                    raise GitHubError("Star listing changed during pagination. Run the check again.")
                previous = starred_at
                if starred_at < start:
                    reached = True
                    break
                scanned += 1
                candidate = _repository_candidate(repo)
                key = candidate["repository"].casefold() if candidate else None
                if candidate and not (starred_at == start and key in seen):
                    found.setdefault(key, {**candidate, "starred_at": starred_at})
            if reached or len(items) < REPOSITORY_PAGE_SIZE:
                break
        else:
            raise ValueError(f"More than {MAX_STARRED_PAGES * REPOSITORY_PAGE_SIZE} stars fall in this window. "
                             "Choose a later --since or page through discover --starred-by.")
        new = list(found.values())[::-1]
        selected = new[:limit]
        through = selected[-1]["starred_at"] if selected else start
        covered = {item["repository"].casefold() for item in selected if item["starred_at"] == through}
        if through == start:
            covered |= seen
        coverage = ("Visible public stars from the window start, oldest first. Private, archived, disabled and "
                    "forked entries are excluded.")
        if len(new) > limit:
            coverage += " Stopped at the result limit."
        return {"starred_by": login, "window_start": start, "returned": len(selected), "repositories": selected,
                "remaining": len(new) - len(selected), "complete": len(new) <= limit, "pages_requested": page,
                "scanned_results": scanned, "next_window": {"start": through, "seen": sorted(covered)},
                "coverage": coverage}

    def snapshot(self, repo: str, *, base_branch: str | None = None) -> tuple[dict, str, dict]:
        validate_repo(repo)
        if base_branch is not None:
            validate_base_branch(base_branch)
        metadata = self.get(f"/repos/{repo}")
        flags = _flags(metadata)
        if flags["private"] or flags["archived"] or flags["disabled"]:
            raise GitHubError("Only active public repositories are supported")
        if base_branch is None:
            branch = metadata.get("default_branch")
            if not isinstance(branch, str) or not branch:
                raise GitHubError("Repository has no default branch")
            commit = self.get(f"/repos/{repo}/commits/{quote(branch, safe='')}")
        else:
            branch = self.get(f"/repos/{repo}/branches/{quote(base_branch, safe='')}")
            commit = branch.get("commit")
            if branch.get("name") != base_branch or not isinstance(commit, dict):
                raise GitHubError("Invalid response for the requested base branch")
        sha = commit.get("sha", "")
        if not _sha(sha):
            raise GitHubError("Invalid commit SHA")
        commit_info = commit.get("commit")
        tree_info = commit_info.get("tree") if isinstance(commit_info, dict) else None
        tree_sha = tree_info.get("sha") if isinstance(tree_info, dict) else None
        if not _sha(tree_sha):
            raise GitHubError("Invalid tree SHA")
        tree = self.get(f"/repos/{repo}/git/trees/{tree_sha}", {"recursive": "1"})
        entries = tree.get("tree")
        if not isinstance(entries, list) or type(tree.get("truncated", False)) is not bool:
            raise GitHubError("Malformed repository tree")
        for entry in entries:
            if (not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
                or entry.get("type") not in ("blob", "tree", "commit") or not _sha(entry.get("sha"))
                or ("size" in entry and (type(entry["size"]) is not int or entry["size"] < 0))):
                raise GitHubError("Malformed repository tree entry")
        return metadata, sha, tree

    def blob(self, repo: str, sha: str, max_bytes: int) -> str:
        validate_repo(repo)
        if not _sha(sha):
            raise ValueError("Invalid blob SHA")
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("Blob size limit must be a nonnegative integer")
        data = self.get(f"/repos/{repo}/git/blobs/{sha}")
        if data.get("encoding") != "base64":
            raise GitHubError("Unsupported blob encoding")
        encoded = data.get("content")
        if not isinstance(encoded, str) or len(encoded) > max_bytes * 2 + 1024:
            raise GitHubError("Blob exceeds the size limit")
        try:
            raw = base64.b64decode("".join(encoded.split()), validate=True)
            if len(raw) > max_bytes or b"\x00" in raw:
                raise ValueError("Binary or oversized blob")
            return raw.decode("utf-8")
        except (ValueError, UnicodeError):
            raise GitHubError("Blob is not bounded UTF-8 text") from None
