"""Read previous GitHub pull request feedback before preparing a contribution."""

import re

from .github import GitHubAccessError, GitHubError, _integer, _issue_date, _issue_text, validate_repo


_PAGE_SIZE = 50
_SEARCH_CAP = 1000
_BODY_LIMIT = 1500
_REQUEST_LIMIT = 50
_SOURCES = (
    ("conversation", "issues/{number}/comments", "issuecomment-"),
    ("reviews", "pulls/{number}/reviews", "pullrequestreview-"),
    ("inline", "pulls/{number}/comments", "discussion_r"),
)


def _has_next(link):
    if not link:
        return False
    relations = re.findall(r'<[^>]+>\s*;\s*rel="([a-z]+)"', link)
    if not relations:
        raise GitHubError("Malformed GitHub pagination header")
    return "next" in relations


def _normalize_feedback(item, source, url, anchor):
    if not isinstance(item, dict):
        raise GitHubError("Malformed GitHub feedback item")
    try:
        identity = _integer(item.get("id"), "Feedback ID", 1)
    except ValueError:
        raise GitHubError("Malformed GitHub feedback ID") from None
    user = item.get("user")
    login = None
    if user is not None:
        login, _ = _issue_text(user.get("login") if isinstance(user, dict) else None, "feedback author", 64)
    body = item.get("body")
    body, truncated = _issue_text("" if body is None else body, "feedback body", _BODY_LIMIT, multiline=True)
    date_key = "submitted_at" if source == "reviews" else "created_at"
    entry = {"id": identity, "author": login, "body": body, "body_truncated": truncated,
             "url": f"{url}#{anchor}{identity}", date_key: _issue_date(item.get(date_key))}
    if source == "reviews":
        entry["state"] = _issue_text(item.get("state"), "review state", 24)[0]
    if source == "inline":
        entry["path"], entry["path_truncated"] = _issue_text(item.get("path"), "review path", 500)
        for key in ("line", "original_line", "in_reply_to_id"):
            value = item.get(key)
            entry[key] = value if type(value) is int and value > 0 else None
    return entry


def _read_feedback(fetch, repository, pr, source, endpoint, anchor, max_pages):
    path = f"/repos/{repository}/" + endpoint.format(number=pr["number"])
    items = []
    seen = set()
    pages = 0
    next_page = 1
    error = None
    for page in range(1, max_pages + 1):
        try:
            data, link = fetch(path, {"per_page": _PAGE_SIZE, "page": page})
            if not isinstance(data, list) or len(data) > _PAGE_SIZE:
                raise GitHubError("Malformed or oversized GitHub feedback page")
            more = _has_next(link)
            batch = [_normalize_feedback(item, source, pr["url"], anchor) for item in data
                     if not (source == "reviews" and isinstance(item, dict) and item.get("state") == "PENDING")]
            identities = {item["id"] for item in batch}
            if len(identities) != len(batch) or not seen.isdisjoint(identities):
                raise GitHubError("GitHub feedback changed during pagination. Retry the read.")
        except GitHubError as failure:
            error = str(failure)
            break
        seen.update(identities)
        items.extend(batch)
        pages = page
        next_page = page + 1 if more else None
        if not more:
            break
    clipped = any(item["body_truncated"] or item.get("path_truncated") for item in items)
    result = {"items": items, "pages": pages, "next_page": next_page,
              "complete": next_page is None and not clipped}
    if error:
        result["error"] = error
    return result


def read_pull_request_feedback(client, repo, author, *, limit=5, page=1, max_pages=2):
    """Read a page of an author's PRs and bounded feedback from each REST source."""
    if not isinstance(author, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", author):
        raise ValueError("Pull request author must be a GitHub login")
    _integer(limit, "Pull requests per page", 1, 20)
    _integer(page, "Search page", 1, (_SEARCH_CAP + limit - 1) // limit)
    _integer(max_pages, "Feedback page limit", 1, 10)
    validate_repo(repo)
    requests = 0
    stop_reason = None
    search = {"page": page, "next_page": None, "total_matches": None, "incomplete_results": None,
              "cap": _SEARCH_CAP, "complete": False,
              "coverage": "GitHub's search index can lag updates. Search pages may change between reads."}
    prs = []

    def fetch(path, params):
        nonlocal requests, stop_reason
        if requests >= _REQUEST_LIMIT:
            stop_reason = "The invocation reached its GitHub request limit."
            raise GitHubError(stop_reason)
        requests += 1
        try:
            return client.get_with_link(path, params)
        except GitHubAccessError as failure:
            stop_reason = str(failure)
            raise

    def result():
        return {"status": "pr_feedback_checked", "repository": repo, "author": author,
                "pull_requests": prs, "complete": search["complete"] and all(pr["complete"] for pr in prs),
                "search": search, "requests": {"used": requests, "limit": _REQUEST_LIMIT,
                                               "stop_reason": stop_reason},
                "feedback_page_limit": max_pages, "feedback_body_limit": _BODY_LIMIT}

    try:
        requests += 1
        client._active_public_repo(repo)
        data, link = fetch("/search/issues", {
            "q": f"repo:{repo} is:pr author:{author}", "sort": "updated", "order": "desc",
            "per_page": limit, "page": page,
        })
    except GitHubAccessError as failure:
        stop_reason = search["error"] = str(failure)
        return result()
    if not isinstance(data, dict):
        raise GitHubError("Malformed GitHub pull request search response")
    total, incomplete, matches = data.get("total_count"), data.get("incomplete_results"), data.get("items")
    if type(total) is not int or total < 0 or type(incomplete) is not bool:
        raise GitHubError("Malformed GitHub pull request search counts")
    if not isinstance(matches, list) or len(matches) > limit:
        raise GitHubError("Malformed or oversized GitHub pull request search page")
    more = _has_next(link) or total > (page - 1) * limit + len(matches)
    next_page = page + 1 if more and page * limit < _SEARCH_CAP else None
    search.update(total_matches=total, incomplete_results=incomplete, next_page=next_page,
                  complete=page == 1 and not incomplete and not more and total == len(matches))
    seen = set()
    for match in matches:
        if not isinstance(match, dict) or not isinstance(match.get("pull_request"), dict):
            raise GitHubError("Expected a pull request in GitHub search results")
        try:
            number = _integer(match.get("number"), "Pull request number", 1)
        except ValueError:
            raise GitHubError("Malformed GitHub pull request number") from None
        url = f"https://github.com/{repo}/pull/{number}"
        user = match.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or login.casefold() != author.casefold():
            raise GitHubError("GitHub pull request does not match the requested author")
        if (not isinstance(match.get("html_url"), str) or match["html_url"].casefold() != url.casefold()
                or match.get("state") not in ("open", "closed") or number in seen):
            raise GitHubError("Malformed or repeated GitHub pull request search item")
        seen.add(number)
        title, truncated = _issue_text(match.get("title"), "pull request title", 256)
        pr = {"number": number, "url": url, "title": title, "title_truncated": truncated,
              "state": match["state"], "merged": match["pull_request"].get("merged_at") is not None}
        feedback = {}
        for name, endpoint, anchor in _SOURCES:
            if stop_reason:
                feedback[name] = {"items": [], "pages": 0, "next_page": 1,
                                  "complete": False, "unread": stop_reason}
            else:
                feedback[name] = _read_feedback(fetch, repo, pr, name, endpoint, anchor, max_pages)
        pr["feedback"] = feedback
        pr["complete"] = not truncated and all(source["complete"] for source in pr["feedback"].values())
        prs.append(pr)
    return result()
