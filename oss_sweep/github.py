"""Bounded, read-only GitHub REST access. Never executes repository contents."""

import base64
from datetime import date, datetime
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
PULL_REQUEST_PAGE_SIZE = 50
MAX_PULL_REQUEST_PAGES = 20


class GitHubError(RuntimeError):
    pass


class GitHubAccessError(GitHubError):
    """GitHub denied this request or asked the client to stop sending requests."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo):
        raise ValueError("Repository must be owner/name")
    if repo.split("/")[1] in (".", ".."):
        raise ValueError("Invalid repository name")
    return repo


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


def _issue_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise GitHubError("Malformed issue timestamp")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise GitHubError("Malformed issue timestamp") from None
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

    def _get_json(self, path: str, params: dict | None = None, *, with_link=False):
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError("Invalid API path")
        url = "https://api.github.com" + path
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "oss-sweep/0.1",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token_name = "GITHUB_TOKEN"
        token = os.environ.get(token_name)
        if not token:
            token_name = "GH_TOKEN"
            token = os.environ.get(token_name)
        if token:
            if any(char.isspace() or not 33 <= ord(char) <= 126 for char in token):
                raise GitHubError(f"{token_name} contains invalid characters")
            headers["Authorization"] = f"Bearer {token}"
        try:
            with self._opener.open(Request(url, headers=headers), timeout=30) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
                link = response.headers.get("Link") if with_link else None
        except HTTPError as error:
            response_headers = error.headers or {}
            retry = response_headers.get("Retry-After")
            reset = response_headers.get("X-RateLimit-Reset")
            suffix = (f"; retry after {retry} seconds" if retry and retry.isdigit() else "")
            suffix += (f"; rate reset Unix time {reset}" if reset and reset.isdigit() else "")
            error_type = GitHubAccessError if error.code in (403, 429) else GitHubError
            raise error_type(f"GitHub returned HTTP {error.code}{suffix}; no retry was made") from None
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
        return (result, link) if with_link else result

    def get(self, path: str, params: dict | None = None) -> dict:
        result = self._get_json(path, params)
        if not isinstance(result, dict):
            raise GitHubError("Expected a GitHub JSON object")
        return result

    def get_list(self, path: str, params: dict | None = None) -> list:
        """Read a REST array without changing get()'s object-only contract."""
        result = self._get_json(path, params)
        if not isinstance(result, list):
            raise GitHubError("Expected a GitHub JSON array")
        return result

    def get_with_link(self, path: str, params: dict | None = None):
        """Read a REST page and its pagination header."""
        return self._get_json(path, params, with_link=True)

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

    def issues(self, repo: str, *, state="open", labels=(), limit=50,
               start_page=1, start_offset=0, max_pages=MAX_ISSUE_PAGES,
               on_page=None) -> dict:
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
        while pages < max_pages:
            params = {"state": state, "sort": "created", "direction": "asc",
                      "per_page": ISSUE_PAGE_SIZE, "page": page}
            if selected_labels:
                params["labels"] = ",".join(selected_labels)
            try:
                items = self.get_list(f"/repos/{repo}/issues", params)
                if not isinstance(items, list) or len(items) > ISSUE_PAGE_SIZE:
                    raise GitHubError("Malformed or oversized issue response page")
                if offset > len(items):
                    raise GitHubError("Issue cursor is outside the returned page")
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
        return response

    def issue(self, repo: str, number: int) -> dict:
        validate_repo(repo)
        _integer(number, "Issue number", 1)
        self._active_public_repo(repo)
        result = _normalized_issue(repo, self.get(f"/repos/{repo}/issues/{number}"))
        if result["number"] != number:
            raise GitHubError("Issue response does not match the requested number")
        return result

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
            items, link = self._get_json(f"/repos/{repo}/pulls", {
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
