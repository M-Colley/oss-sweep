"""List local coordinator consent records without publishing or changing grants."""

from .config import issue_exclusions
from .gate import DAILY_ISSUE_LIMIT
from .github import GitHubError
from .publication import _metadata, _repo, _utc, _witness, exclusions
from .repositories import normalize_repository_exclusion

ISSUE_SCOPES = frozenset({"sweep-issues", "sweep-auto-fixes"})


def _records(authority):
    with authority._db() as db:
        rows = db.execute("""
            SELECT p.project AS project, p.cap AS daily_limit, a.max_open,
                   a.publisher, a.repository_id, a.witness, a.expires, a.url, a.scope
              FROM policy p
              LEFT JOIN authorizations a ON a.project=p.project AND a.url=p.consent
             UNION ALL
            SELECT project, NULL, NULL, publisher, repository_id,
                   witness, expires, url, 'sweep-issues'
              FROM issue_grants
             ORDER BY project, scope
        """)
        return [dict(row) for row in rows]


def _status(row, stops, now):
    if row["daily_limit"] == 0:
        return "paused"
    if not row["url"]:
        return "offline_only"
    repo = row["project"].removeprefix("https://github.com/")
    if repo in stops or repo.split("/")[0] + "/*" in stops:
        return "excluded"
    if _utc(row["expires"]) <= now:
        return "expired"
    return "recorded"


def _verify(authority, grants):
    """Make network reads after closing the local database transaction."""
    pending = [row for row in grants if row["status"] == "recorded"]
    if not pending:
        return
    try:
        account = authority.api.viewer_login()
    except (GitHubError, OSError):
        for row in pending:
            row["status"] = "unverified"
        return
    for row in pending:
        row["status"] = "changed"
        if row["publisher"].lower() != account.lower():
            continue
        try:
            repo = _repo(row["project"])
            issues = row["scope"] in ISSUE_SCOPES
            if _metadata(authority.api, repo, issues=issues) != row["repository_id"]:
                continue
            witness = _witness(
                authority.api,
                repo,
                row["url"],
                account,
                authority._time(),
                scope=row["scope"],
            )
            if witness == (row["witness"], row["expires"]):
                row["status"] = "verified"
        except ValueError:
            row["status"] = "changed"
        except (GitHubError, OSError):
            row["status"] = "unverified"


def permissions(authority, *, verify=False):
    """Return a timestamped snapshot. Publication always rechecks live consent."""
    shared = exclusions()
    local = {
        normalize_repository_exclusion(value)
        for value in authority.config.get("repositories", {}).get("exclude", [])
    }
    stops = shared | local
    now = authority._time()
    grants = _records(authority)
    for row in grants:
        if row["scope"] in ISSUE_SCOPES:
            row["daily_issue_limit"] = DAILY_ISSUE_LIMIT
        row["status"] = _status(row, stops, now)
    if verify:
        _verify(authority, grants)
    return dict(
        as_of=now.isoformat(),
        verification_requested=verify,
        exclusions={
            "OSS_SWEEP_POLICY_FILE": sorted(shared),
            "repositories.exclude": sorted(local),
            "issues.exclude": [
                f"{repo}#{n}" for repo, n in sorted(issue_exclusions(authority.config))
            ],
        },
        grants=grants,
    )
