"""Classify bounded GitHub events. Keep free text out of local alerts."""

from datetime import datetime
from hashlib import sha256
import re

from .github import GitHubError, MAINTAINER_ASSOCIATIONS


_DRAFT_REQUEST = re.compile(
    r"(?:please |can you |could you |would you )?"
    r"(?:convert|mark|move|switch|change|set|keep|make|put|turn)"
    r"(?: (?:this|the|your|it|pr|pull request|back|as|to|into|in|a)){0,7}"
    r" drafts?(?: pr| mode| status)?(?: please)?[.!?]*"
)
_REFRESH_REQUEST = re.compile(
    r"(?:please |can you |could you |would you )?"
    r"(?:rebase|update|refresh)(?: (?:this|the|your|it|pr|pull request|branch)){0,4}"
    r"(?: (?:on|onto|against|from|with) (?:main|master|develop))?(?: please)?[.!?]*"
)
_REGRESSION = re.compile(
    r"\b(?:regress(?:ion|ions|ed|ing)|slowdown|slower|broke|breaks|breaking"
    r"|crash(?:es|ed|ing)?|fails?|failing|failure|revert(?:ed|ing)?)\b"
)
_NEGATION = re.compile(
    r"\b(?:no|without|avoid(?:ed|ing)?|fixed|fixes|prevented|not|didn['’]t)"
    r"(?: \w+){0,3} $"
)


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp
    except (ValueError, TypeError):
        pass
    raise GitHubError("GitHub returned an invalid pull request event timestamp.")


def _body(item):
    text = item.get("bodyText")
    if not isinstance(text, str):
        return ""
    return " ".join(text.casefold().split())


def maintainer(item):
    author = item.get("author")
    return (
        isinstance(author, dict)
        and author.get("__typename") == "User"
        and item.get("authorAssociation") in MAINTAINER_ASSOCIATIONS
        and not item.get("viewerDidAuthor")
        and not item.get("isMinimized")
    )


def feedback_id(item):
    """Treat identical feedback from the same person as one request."""
    identity = item.get("id")
    if (
        not isinstance(identity, str)
        or not 1 <= len(identity) <= 256
        or not all(33 <= ord(char) <= 126 for char in identity)
    ):
        raise GitHubError("GitHub returned an invalid discussion event ID.")
    body = _body(item)
    login = (item.get("author") or {}).get("login")
    if not body or not login:
        return identity, ""
    return identity, sha256(f"{login}\0{body}".encode()).hexdigest()


def satisfied(pr, item, stamp):
    """Retire only requests with state evidence. Formal decisions stay separate."""
    body = _body(item)
    if pr.get("isDraft") and _DRAFT_REQUEST.fullmatch(body):
        return True
    if not pr.get("isDraft") and re.fullmatch(
        r"(?:please )?(?:mark|make|set) (?:this|it|this pr) (?:as )?ready for review[.!?]*",
        body,
    ):
        return True
    if re.fullmatch(
        r"(?:thanks|thank you|lgtm|looks good(?: to me)?|approved)[.! ]*", body
    ):
        return True
    if item.get("__typename") == "PullRequestReview":
        # Inline-only reviews are represented by their living threads.
        if not body and (item.get("comments") or {}).get("totalCount"):
            return True
        # A commit supersedes code. It does not answer a reviewer's policy question.
    if _REFRESH_REQUEST.fullmatch(body):
        nodes = (pr.get("commits") or {}).get("nodes") or []
        commit = (nodes[0] or {}).get("commit") if nodes else None
        if (
            commit
            and commit.get("oid") == pr.get("headRefOid")
            and commit.get("committedDate")
        ):
            return timestamp(commit["committedDate"]) > stamp
    return False


def active_thread(pr, cutoff):
    """Find the newest unanswered maintainer comment on a current review thread."""
    connection = pr.get("reviewThreads")
    if connection is None and "reviewThreads" not in pr:
        return None
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list):
        raise GitHubError("GitHub returned malformed review threads.")
    newest = None
    for thread in nodes:
        if not isinstance(thread, dict) or type(thread.get("isResolved")) is not bool:
            raise GitHubError("GitHub returned a malformed review thread.")
        if thread["isResolved"] or thread.get("isOutdated"):
            continue
        connection = thread.get("comments")
        comments = connection.get("nodes") if isinstance(connection, dict) else None
        if (
            not isinstance(comments, list)
            or not comments
            or not isinstance(comments[-1], dict)
        ):
            raise GitHubError("GitHub did not return a review thread's last comment.")
        item = comments[-1]
        if not maintainer(item):
            continue
        stamp = timestamp(item.get("createdAt"))
        if stamp < cutoff or satisfied(pr, item, stamp):
            continue
        if newest is None or stamp > newest[0]:
            newest = stamp, feedback_id(item)
    return newest


def post_merge_signal(pr, item):
    """Return a possible regression report or a directly linked revert."""
    kind = item.get("__typename")
    if kind in {"IssueComment", "PullRequestReview"}:
        if not maintainer(item):
            return None
        body = _body(item)
        if any(
            not _NEGATION.search(body[max(0, m.start() - 70) : m.start()])
            for m in _REGRESSION.finditer(body)
        ):
            return "regression", "Check a possible regression reported after merge."
        return None
    if item.get("isCrossRepository") is not False:
        return None
    if kind == "CrossReferencedEvent":
        source = item.get("source") or {}
        if not isinstance(source, dict):
            raise GitHubError("GitHub returned an invalid linked pull request.")
        if source.get("__typename") != "PullRequest" or source.get("state") not in {
            "OPEN",
            "MERGED",
        }:
            return None
        title = source.get("title")
        number = source.get("number")
        if type(number) is not int or number < 1:
            return None
        action = "Merged" if source["state"] == "MERGED" else "Proposed"
        message = f"{action} revert linked by PR #{number}. Check the impact."
    elif kind == "ReferencedEvent":
        commit = item.get("commit")
        title = commit.get("messageHeadline") if isinstance(commit, dict) else None
        message = "A linked commit may revert this change. Check the impact."
    else:
        return None
    if not isinstance(title, str) or not re.match(r"^revert\b", title, re.I):
        return None
    # A linked PR may be reverting an unrelated change in the same project.
    original = pr.get("title")
    if re.search(rf"#{pr['number']}\b", title) or (
        isinstance(original, str)
        and original
        and title.casefold() == f'revert "{original}"'.casefold()
    ):
        return "revert", message
    return None
