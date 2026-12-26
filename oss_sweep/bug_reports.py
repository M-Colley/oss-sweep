"""File one attributed issue from a reviewed reproduction. Never retry a write."""

from datetime import datetime, timedelta
import re

from .gate import _literal, _text, project_url, DAILY_ISSUE_LIMIT
from .github import GitHubError, _has_next_link
from .publication import (
    Authority,
    DISCLOSURE,
    _metadata,
    _positive,
    _repo,
    _user,
    _utc,
    _witness,
    report_digest,
)


def template():
    return dict(
        project="",
        title="",
        revision="",
        impact="",
        steps=[""],
        expected="",
        actual="",
        reporter="",
        reviewer="",
        independent_reproduction=False,
        project_policy="",
        owner_policy="",
        safe_to_publish=False,
        deduplicated=False,
        policy_compliant=False,
        operator_approved=False,
        checked_at="",
    )


def render(report):
    title = _text(report.get("title"), "title", 200)
    if "@" in title or DISCLOSURE in title:
        raise ValueError("Use a factual issue title without mentions or disclosure")
    revision = _text(report.get("revision"), "revision")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Identify the exact affected Git commit")
    steps = report.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError("Supply 1 to 12 reproduction steps")
    actual, expected, impact = [
        _literal(_text(report.get(k), k, 1200))
        for k in ("actual", "expected", "impact")
    ]
    if actual == expected:
        raise ValueError("Describe the observed difference")
    lines = [
        DISCLOSURE,
        "",
        impact,
        "",
        f"Affected commit: {revision}",
        "",
        "## Steps to reproduce",
        "",
    ]
    lines.extend(
        f"{n}. {_literal(_text(step, 'step', 1200))}" for n, step in enumerate(steps, 1)
    )
    lines.extend(
        [
            "",
            "## Expected behavior",
            "",
            expected,
            "",
            "## Observed behavior",
            "",
            actual,
        ]
    )
    body = "\n".join(lines)
    if body.count(DISCLOSURE) != 1:
        raise ValueError("The disclosure is inserted automatically")
    return dict(title=title, body=body)


def _review(report, now):
    for key in (
        "deduplicated",
        "independent_reproduction",
        "safe_to_publish",
        "policy_compliant",
        "operator_approved",
    ):
        if report.get(key) is not True:
            raise ValueError(f"Confirm {key} before filing this issue")
    if (
        _text(report.get("reporter"), "reporter").casefold()
        == _text(report.get("reviewer"), "reviewer").casefold()
    ):
        raise ValueError("Require a second reviewer for the reproduction")
    for field in ("project_policy", "owner_policy"):
        _text(report.get(field), field)
    if not timedelta(0) <= now - _utc(report.get("checked_at")) <= timedelta(hours=24):
        raise ValueError("Refresh the issue review within 24 hours")


def _grant(db, project, now):
    row = db.execute(
        """SELECT a.* FROM authorizations a JOIN policy p USING(project)
        WHERE project=? AND p.cap>0 AND p.consent=a.url AND a.scope='sweep-auto-fixes'""",
        (project,),
    ).fetchone()
    if not row:
        row = db.execute(
            "SELECT *, 'sweep-issues' AS scope FROM issue_grants WHERE project=?",
            (project,),
        ).fetchone()
    if not row or _utc(row["expires"]) <= now:
        raise ValueError("Require current sweep-issues or sweep-auto-fixes consent")
    return row


def _check_duplicate(api, repo, title):
    # Check both issues and PRs. Operator review must also cover similar wording and comments.
    terms = " ".join(re.findall(r"\w+", title))[:120]
    if not terms:
        raise ValueError("Supply searchable words in the issue title")
    results = api.get(
        "/search/issues", dict(q=f'repo:{repo} in:title "{terms}"', per_page=5)
    )
    if (
        not isinstance(results, dict)
        or results.get("incomplete_results") is not False
        or type(results.get("total_count")) is not int
        or results["total_count"] < 0
        or not isinstance(results.get("items"), list)
    ):
        raise GitHubError("Incomplete issue and pull request search")
    if results["total_count"] or results["items"]:
        raise ValueError(
            "Possible duplicate issue or PR. Inspect and reuse existing work"
        )


def _recent(api, repo, account, since):
    seen = set()
    last = None
    for page in range(1, 101):
        rows, link = api.get_with_link(
            f"/repos/{repo}/issues",
            dict(
                state="all",
                creator=account,
                sort="created",
                direction="desc",
                per_page=50,
                page=page,
            ),
        )
        if (
            not isinstance(rows, list)
            or len(rows) > 50
            or (not rows and _has_next_link(link))
        ):
            raise GitHubError("Incomplete issue listing")
        for item in rows:
            if not isinstance(item, dict) or _user(item) != account.lower():
                raise GitHubError("Unexpected issue author")
            stamp = _utc(item.get("created_at"))
            if (last and stamp > last) or _positive(item.get("number")) in seen:
                raise GitHubError("Issue listing changed. Recheck")
            last = stamp
            seen.add(item["number"])
            if stamp.date() < since:
                return
            if "pull_request" in item and (
                not isinstance(item["pull_request"], dict)
                or str(item["pull_request"].get("url")).lower()
                != f"https://api.github.com/repos/{repo}/pulls/{item['number']}"
            ):
                raise GitHubError("Unrecognised pull request in issue listing")
            if "pull_request" not in item:
                yield item
        if not _has_next_link(link):
            return
    raise GitHubError("Issue listing incomplete")


def _complete(db, project, digest, account, item):
    if not isinstance(item, dict) or "pull_request" in item:
        raise GitHubError("Missing issue receipt. Reconcile before retrying")
    number = _positive(item.get("number"))
    url = f"{project}/issues/{number}"
    if (
        _user(item) != account.lower()
        or str(item.get("html_url")).lower() != url
        or report_digest(item) != digest
    ):
        raise GitHubError("Issue receipt differs from the submitted report")
    created = _utc(item.get("created_at"))
    _utc(item.get("updated_at"))
    db.execute(
        """UPDATE bug_reports SET number=?,created=?,updated=?
                 WHERE project=? AND digest=? AND number IS NULL""",
        (number, created.date().isoformat(), item["updated_at"], project, digest),
    )
    return dict(status="filed", url=url, demand_url=url, report_sha256=digest)


class IssueAuthority(Authority):
    def file_report(self, report, *, submit=False, offline=False):
        project = project_url(_text(report.get("project"), "project"))
        repo = _repo(project)
        data = render(report)
        digest = report_digest(data)
        if offline:
            if submit:
                raise ValueError("Offline drafts cannot be submitted")
            return dict(status="local_only", project=project, **data)
        with self._lock(project):
            self._check(repo)
            with self._db() as db:
                old = db.execute(
                    "SELECT number FROM bug_reports WHERE project=? AND digest=?",
                    (project, digest),
                ).fetchone()
                if old and old["number"]:
                    return dict(
                        status="already_filed", url=f"{project}/issues/{old['number']}"
                    )
                self._no_pending(db, project)
                grant = _grant(db, project, self._time())
            _review(report, self._time())
            account = self.api.viewer_login()
            if (
                account.lower() != grant["publisher"].lower()
                or _metadata(self.api, repo, issues=True) != grant["repository_id"]
            ):
                raise ValueError("Publisher or repository identity changed")
            day = self._time().date()
            if next(_recent(self.api, repo, account, day), None) is not None:
                raise ValueError("Daily issue limit reached")
            _check_duplicate(self.api, repo, data["title"])
            if _witness(
                self.api,
                repo,
                grant["url"],
                account,
                self._time(),
                scope=grant["scope"],
            ) != (grant["witness"], grant["expires"]):
                raise ValueError("Issue consent changed")
            with self._db() as db:
                if (
                    db.execute(
                        "SELECT count(*) FROM bug_reports WHERE project=? AND created=?",
                        (project, day.isoformat()),
                    ).fetchone()[0]
                    >= DAILY_ISSUE_LIMIT
                ):
                    raise ValueError("Daily issue limit reached")
                if (
                    _grant(db, project, self._time()) != grant
                    or day != self._time().date()
                ):
                    raise ValueError("Issue policy or UTC day changed")
                if not submit:
                    return dict(
                        status="preview",
                        project=project,
                        scope=grant["scope"],
                        report_sha256=digest,
                        **data,
                    )
                db.execute(
                    """INSERT INTO bug_reports(project,digest,repository_id,publisher,consent,scope,revision,started)
                        VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        project,
                        digest,
                        grant["repository_id"],
                        account,
                        grant["url"],
                        grant["scope"],
                        report["revision"],
                        self._time().isoformat(),
                    ),
                )
            with self._db() as db:
                self._check(repo)
                if (
                    _grant(db, project, self._time()) != grant
                    or day != self._time().date()
                ):
                    raise ValueError("Issue submission on hold. Reconcile this project")
                receipt = self.api.create_issue(repo, data)
                return _complete(db, project, digest, account, receipt)

    def reconcile_issue(self, project, *, confirm_absent=None):
        project = project_url(project)
        repo = _repo(project)
        with self._lock(project):
            with self._db() as db:
                row = db.execute(
                    "SELECT * FROM bug_reports WHERE project=? AND number IS NULL",
                    (project,),
                ).fetchone()
            if not row:
                return dict(status="clear", project=project)
            account = self.api.viewer_login()
            if (
                account.lower() != row["publisher"].lower()
                or _metadata(self.api, repo, issues=True) != row["repository_id"]
            ):
                raise ValueError("Reconcile with the original project and account")
            started = datetime.fromisoformat(row["started"])
            recent = list(_recent(self.api, repo, account, started.date()))
            matches = [item for item in recent if report_digest(item) == row["digest"]]
            with self._db() as db:
                if len(matches) == 1:
                    return _complete(db, project, row["digest"], account, matches[0])
                if matches:
                    raise ValueError(
                        "Ambiguous issue receipts. Investigate before retrying"
                    )
                if confirm_absent == row[
                    "digest"
                ] and self._time() - started >= timedelta(minutes=10):
                    db.execute(
                        "DELETE FROM bug_reports WHERE project=? AND number IS NULL",
                        (project,),
                    )
                    return dict(status="cleared_by_operator", project=project)
                return dict(
                    status="uncertain", project=project, report_sha256=row["digest"]
                )
