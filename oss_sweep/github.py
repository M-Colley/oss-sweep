"""Bounded, read-only GitHub REST access. Never executes repository contents."""

import base64
from http.client import HTTPException
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class GitHubError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo):
        raise ValueError("Repository must be owner/name")
    if repo.split("/")[1] in (".", ".."):
        raise ValueError("Invalid repository name")
    return repo


def _sha(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{40}", value) is not None


def _flags(metadata):
    names = ("private", "archived", "disabled", "fork")
    if any(type(metadata.get(name, False)) is not bool for name in names):
        raise GitHubError("Malformed repository visibility flags")
    return {name: metadata.get(name, False) for name in names}


class GitHubClient:
    def __init__(self):
        self._opener = build_opener(_NoRedirect())

    def get(self, path: str, params: dict | None = None) -> dict:
        if not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError("Invalid API path")
        url = "https://api.github.com" + path
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "oss-sweep/0.1",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            if any(char.isspace() or not 33 <= ord(char) <= 126 for char in token):
                raise GitHubError("GITHUB_TOKEN contains invalid characters")
            headers["Authorization"] = f"Bearer {token}"
        try:
            with self._opener.open(Request(url, headers=headers), timeout=30) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            retry = (error.headers or {}).get("Retry-After")
            reset = (error.headers or {}).get("X-RateLimit-Reset")
            suffix = (f"; retry after {retry} seconds" if retry and retry.isdigit() else "")
            suffix += (f"; rate reset Unix time {reset}" if reset and reset.isdigit() else "")
            raise GitHubError(f"GitHub returned HTTP {error.code}{suffix}; no retry was made") from None
        except (URLError, OSError, TimeoutError, HTTPException):
            raise GitHubError("GitHub request failed; no retry was made") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise GitHubError("GitHub response exceeded the size limit")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError):
            raise GitHubError("GitHub returned invalid JSON") from None
        if not isinstance(result, dict):
            raise GitHubError("Expected a GitHub JSON object")
        return result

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
                if not isinstance(repo, dict):
                    raise GitHubError("Malformed repository search entry")
                if any(_flags(repo).values()):
                    continue
                try:
                    name = validate_repo(repo.get("full_name"))
                except ValueError:
                    raise GitHubError("Malformed repository name in search results") from None
                url, stars, license_data = repo.get("html_url"), repo.get("stargazers_count", 0), repo.get("license")
                if not isinstance(url, str) or url.lower() != f"https://github.com/{name}".lower():
                    raise GitHubError("Malformed repository URL in search results")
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
                if name.casefold() in seen:
                    continue
                seen.add(name.casefold())
                repos.append({"repository": name, "url": url,
                              "description": repo.get("description"), "stars": repo.get("stargazers_count", 0),
                              "language": repo.get("language"), "pushed_at": repo.get("pushed_at"),
                              "license": license_id})
                if len(repos) == limit:
                    break
            if len(items) < 100 or page == 10:
                break
            page += 1
        return {"query": query, "total_matches": total, "incomplete_results": incomplete,
                "returned": len(repos), "search_cap": 1000, "repositories": repos,
                "search_requests": requests, "scanned_results": scanned,
                "coverage": "A bounded search, not a complete GitHub inventory. Results are sorted by update time."}

    def snapshot(self, repo: str) -> tuple[dict, str, dict]:
        validate_repo(repo)
        metadata = self.get(f"/repos/{repo}")
        flags = _flags(metadata)
        if flags["private"] or flags["archived"] or flags["disabled"]:
            raise GitHubError("Only active public repositories are supported")
        branch = metadata.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise GitHubError("Repository has no default branch")
        commit = self.get(f"/repos/{repo}/commits/{quote(branch, safe='')}")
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
