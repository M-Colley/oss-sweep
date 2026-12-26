"""A single trusted coordinator owns the ledger and GitHub write credentials."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote

from .config import issue_exclusions
from .gate import _text, parse_object, project_url
from .github import (
    GitHubClient,
    GitHubError,
    MAINTAINER_ASSOCIATIONS,
    _has_next_link,
    _issue_date,
    validate_base_branch,
)
from .repositories import exclusive_lock, normalize_repository_exclusion


class PublisherGitHub(GitHubClient):
    """The only write operation. Never retry a submission at the transport layer."""

    def create_pull(self, repo, data):
        return self._request_json(f"/repos/{repo}/pulls", payload=data)


def exclusions():
    """Re-read an operator-managed stop list. A configured but unreadable file blocks work."""
    if "OSS_SWEEP_POLICY_FILE" not in os.environ:
        return set()
    path = Path(os.environ["OSS_SWEEP_POLICY_FILE"])
    if not path.is_absolute():
        raise ValueError("OSS_SWEEP_POLICY_FILE must be an absolute path")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("The exclusion file exceeds 1 MiB")
    obj = parse_object(raw.decode("utf-8-sig"))
    if set(obj) != {"exclude"} or not isinstance(obj["exclude"], list):
        raise ValueError("Expected a JSON object with an exclude array")
    return {normalize_repository_exclusion(v) for v in obj["exclude"]}


def plan_template(identity):
    return dict(
        identity=identity,
        verification_sha256="",
        branch="",
        base_branch="",
        title="",
        approved_body="",
        demand_url="",
        impact="",
        project_policy="",
        owner_policy="",
        checked_at="",
        policy_compliant=False,
        independent_evidence_checked=False,
    )


def _repo(project):
    project = project_url(project)
    if not project.startswith("https://github.com/"):
        raise ValueError(
            "Verified publication currently supports public GitHub repositories"
        )
    return project.removeprefix("https://github.com/")


def _positive(item):
    if type(item) is not int or item < 1:
        raise GitHubError("Missing or invalid GitHub ID")
    return item


def _user(record):
    user = record.get("user")
    if (
        not isinstance(user, dict)
        or not isinstance(user.get("login"), str)
        or not user["login"]
    ):
        raise GitHubError("Missing GitHub account")
    return user["login"].lower()


def _issue_link(repo, url):
    m = re.fullmatch(
        r"https://github\.com/([a-z0-9_.-]+/[a-z0-9_.-]+)/issues/([1-9]\d{0,9})(?:#issuecomment-([1-9]\d{0,19}))?",
        url,
        re.I | re.ASCII,
    )
    if not m or m[1].lower() != repo:
        raise ValueError("Supply the GitHub issue or issue comment URL on this project")
    return int(m[2]), m[3]


def _utc(stamp):
    return datetime.fromisoformat(_issue_date(stamp, "UTC timestamp"))


def _metadata(api, repo):
    meta = api.get(f"/repos/{repo}")
    if (
        str(meta.get("full_name")).lower() != repo
        or any(meta.get(k) is not False for k in ("private", "archived", "disabled"))
        or meta.get("has_pull_requests") is not True
    ):
        raise ValueError(
            "Verify the current public project and its pull request settings"
        )
    rule = meta.get("pull_request_creation_policy")
    if rule != "all" and not (
        rule == "collaborators_only"
        and isinstance(meta.get("permissions"), dict)
        and meta["permissions"].get("push") is True
    ):
        raise ValueError("Pull request policy does not confirm publication access")
    return _positive(meta.get("id"))


def _comment(api, repo, url, account):
    _, comment = _issue_link(repo, url)
    if not comment:
        raise ValueError("A separate maintainer issue comment is required")
    item = api.get(f"/repos/{repo}/issues/comments/{comment}")
    if (
        _positive(item.get("id")) != int(comment)
        or str(item.get("html_url")).lower() != url.lower()
        or item.get("author_association") not in MAINTAINER_ASSOCIATIONS
        or _user(item) == account.lower()
        or item["user"].get("type") != "User"
    ):
        raise ValueError(
            "Require the exact comment by an independent project maintainer"
        )
    return item


def _witness(api, repo, url, account, now):
    item = _comment(api, repo, url, account)
    parts = str(item.get("body")).strip().split(" ")
    if (
        len(parts) != 7
        or parts[:4] != ["OSS", "Sweep", "consent", "v1"]
        or parts[4].lower() != repo
        or parts[5] != "sweep-publication"
        or _utc(parts[6]) <= now
    ):
        raise ValueError("Missing, expired or out-of-scope publication consent")
    return _positive(item["user"].get("id")), parts[6]


def _pages(api, repo, **params):
    seen = set()
    for i in range(1, 101):
        items, link = api.get_with_link(
            f"/repos/{repo}/pulls", dict(params, per_page=50, page=i)
        )
        more = _has_next_link(link)
        if not isinstance(items, list) or len(items) > 50 or (more and not items):
            raise GitHubError("Incomplete pull request page")
        for item in items:
            if not isinstance(item, dict) or _positive(item.get("number")) in seen:
                raise GitHubError(
                    "Pull request pages changed. Recheck before publication"
                )
            seen.add(item["number"])
            yield item
        if not more:
            return
    raise GitHubError("Pull request listing incomplete. Publication is on hold")


def _live(api, repo, account, day, max_open):
    opened = set()
    for item in _pages(api, repo, state="open"):
        if _user(item) == account.lower():
            opened.add(item["number"])
            if len(opened) >= max_open:
                raise ValueError(
                    "Open pull request allowance reached. Finish existing work first"
                )
    today = set()
    last = None
    for item in _pages(api, repo, state="all", sort="created", direction="desc"):
        stamp = _utc(item.get("created_at"))
        if stamp.date() > day or (last and last < stamp):
            raise GitHubError("Inconsistent GitHub creation times")
        last = stamp
        if stamp.date() < day:
            break
        if _user(item) == account.lower():
            today.add(item["number"])
            # A PR created between the open and all-state snapshots still consumes capacity.
            if item.get("state") not in {"open", "closed"}:
                raise GitHubError("Malformed pull request state")
            if item["state"] == "open":
                opened.add(item["number"])
                if len(opened) >= max_open:
                    raise ValueError("Open pull request allowance reached")
    return today


class Authority:
    def __init__(self, gate, api=None, *, clock=lambda: datetime.now(UTC), config=None):
        self.path = gate.path
        self.api = api or PublisherGitHub()
        self.clock = clock
        self.config = config or {}

    def _time(self):
        return self.clock().astimezone(UTC)

    def _check(self, repo, issue=None):
        denied = exclusions()
        denied.update(
            normalize_repository_exclusion(v)
            for v in self.config.get("repositories", {}).get("exclude", [])
        )
        if (
            repo in denied
            or repo.split("/")[0] + "/*" in denied
            or (repo, issue) in issue_exclusions(self.config)
        ):
            raise ValueError("Project, owner or issue excluded by coordinator policy")

    def _lock(self, project):
        key = sha256(project.encode()).hexdigest()
        return exclusive_lock(
            self.path.parent / ("publication-" + key + ".lock"),
            label="Project publication",
        )

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=35)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def authorize(self, project, url, *, limit=1, max_open=1):
        repo = _repo(project)
        project = project_url(project)
        self._check(repo)
        if any(type(n) is not int or not 1 <= n <= 10 for n in (limit, max_open)):
            raise ValueError("Daily and outstanding limits must be 1 to 10")
        with self._lock(project):
            account = self.api.viewer_login()
            rid = _metadata(self.api, repo)
            witness, expires = _witness(self.api, repo, url, account, self._time())
            with self._db() as db:
                if db.execute("SELECT 1 FROM revoked WHERE url=?", (url,)).fetchone():
                    raise ValueError(
                        "Revoked evidence requires a new maintainer comment"
                    )
                old = db.execute(
                    "SELECT * FROM authorizations WHERE project=?", (project,)
                ).fetchone()
                if old and (
                    old["repository_id"] != rid
                    or old["publisher"].lower() != account.lower()
                ):
                    raise ValueError(
                        "Repository or publisher changed. Pause and reconcile first"
                    )
                if (
                    old
                    and old["url"].lower() == url.lower()
                    and (old["witness"] != witness or old["expires"] != expires)
                ):
                    raise ValueError("Changed terms require a fresh consent comment")
                if old and old["url"].lower() != url.lower():
                    db.execute("INSERT OR IGNORE INTO revoked VALUES(?)", (old["url"],))
                db.execute(
                    "INSERT OR REPLACE INTO policy VALUES(?,?,?)", (project, url, limit)
                )
                db.execute(
                    """INSERT INTO authorizations VALUES(?,?,?,?,?,?,?)
                              ON CONFLICT(project) DO UPDATE SET url=excluded.url,
                              witness=excluded.witness,expires=excluded.expires,max_open=excluded.max_open""",
                    (project, rid, account, url, witness, expires, max_open),
                )
        return dict(
            status="authorized",
            project=project,
            account=account,
            expires=expires,
            daily_limit=limit,
            max_open=max_open,
        )

    def _grant(self, db, project):
        row = db.execute(
            """SELECT a.*,p.cap FROM authorizations a JOIN policy p USING(project)
                     WHERE project=? AND p.cap>0 AND p.consent=a.url""",
            (project,),
        ).fetchone()
        if not row or _utc(row["expires"]) <= self._time():
            raise ValueError("Project paused or missing a current gate authorization")
        return row

    def _demand(self, repo, plan, issue, account):
        if (
            plan.get("policy_compliant") is not True
            or plan.get("independent_evidence_checked") is not True
        ):
            raise ValueError(
                "Confirm upstream policy and independently verified evidence"
            )
        for key in ("impact", "project_policy", "owner_policy", "title", "demand_url"):
            _text(plan.get(key), key)
        if (
            not isinstance(plan.get("approved_body"), str)
            or not 0 < len(plan["approved_body"].strip()) <= 60000
        ):
            raise ValueError("Supply the final, operator-approved PR body")
        age = self._time() - _utc(plan.get("checked_at"))
        if age < timedelta(0) or age > timedelta(hours=24):
            raise ValueError("Refresh the policy and evidence checks within 24 hours")
        url = plan["demand_url"]
        number, comment = _issue_link(repo, url)
        if issue is not None and number != issue:
            raise ValueError("Demand must match the issue in the task")
        src = self.api.get(f"/repos/{repo}/issues/{number}")
        if (
            src.get("state") != "open"
            or "pull_request" in src
            or str(src.get("html_url")).lower() != url.split("#")[0].lower()
        ):
            raise ValueError("Demand requires an open upstream issue")
        if _utc(src.get("updated_at")) > _utc(plan["checked_at"]):
            raise ValueError("Issue discussion changed. Review it and refresh the plan")
        if comment:
            request = _comment(self.api, repo, url, account)
            expected = f"OSS Sweep request v1 {repo}#{number}"
            if str(request.get("body")).strip().lower() != expected.lower():
                raise ValueError(
                    f"Require the maintainer's explicit invitation: {expected}"
                )
        elif _user(src) == account.lower() or src["user"].get("type") != "User":
            raise ValueError(
                "The publisher cannot supply their own demand. Link a maintainer response"
            )
        return number

    def _branches(self, repo, account, plan):
        owner, name = repo.split("/")
        source = repo if owner == account.lower() else f"{account}/{name}"
        for target, branch, key in (
            (repo, plan.get("base_branch"), "base"),
            (source, plan.get("branch"), "head"),
        ):
            path = quote(validate_base_branch(branch), safe="/")
            actual = self.api.get(f"/repos/{target}/git/ref/heads/{path}").get("object")
            if (
                not isinstance(actual, dict)
                or actual.get("sha") != plan["identity"][key]
            ):
                raise ValueError(f"Remote {key} moved. Rebuild evidence and review")
        return plan["branch"] if source == repo else f"{account}:{plan['branch']}"

    def _complete(self, db, project, row, item, account):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("head"), dict)
            or not isinstance(item.get("base"), dict)
        ):
            raise GitHubError("Missing publication receipt. Reconcile this project")
        number = _positive(item.get("number"))
        url = f"{project}/pull/{number}"
        head = item.get("head") or {}
        if (
            _user(item) != account.lower()
            or str(item.get("html_url")).lower() != url
            or head.get("sha") != row["head"]
            or head.get("label") != row["branch"]
            or item["base"].get("ref") != row["target"]
            or not row["approved_base"]
            or item["base"].get("sha") != row["approved_base"]
        ):
            raise GitHubError(
                "Receipt differs from the approved submission. Inspect it before reconciliation"
            )
        created = _utc(item.get("created_at")).date().isoformat()
        db.execute(
            "UPDATE publications SET number=?,created=? WHERE project=? AND head=?",
            (number, created, project, row["head"]),
        )
        return dict(status="published", url=url, day_utc=created, head=row["head"])

    def publish(self, plan, *, issue=None, submit=False):
        ident = plan["identity"]
        project = project_url(ident["project"])
        repo = _repo(project)
        with self._lock(project):
            self._check(repo, issue)
            with self._db() as db:
                grant = self._grant(db, project)
                old = db.execute(
                    "SELECT * FROM publications WHERE project=? AND (head=? OR digest=?)",
                    (project, ident["head"], ident["patch_sha256"]),
                ).fetchone()
                if old and old["number"]:
                    return dict(
                        status="already_published",
                        url=f"{project}/pull/{old['number']}",
                    )
                if db.execute(
                    "SELECT 1 FROM publications WHERE project=? AND number IS NULL",
                    (project,),
                ).fetchone():
                    raise ValueError(
                        "Uncertain submission. Run gate reconcile before retrying"
                    )
            account = self.api.viewer_login()
            if (
                account.lower() != grant["publisher"].lower()
                or _metadata(self.api, repo) != grant["repository_id"]
            ):
                raise ValueError("Publisher or repository identity changed")
            day = self._time().date()
            live = _live(self.api, repo, account, day, grant["max_open"])
            if day != self._time().date():
                raise ValueError("UTC day changed. Recheck")
            number = self._demand(repo, plan, issue, account)
            self._check(repo, number)
            if plan["demand_url"].lower() == grant["url"].lower():
                raise ValueError("Project consent cannot also establish demand")
            candidate = f"issue/{number}"
            source = self._branches(repo, account, plan)
            witness = _witness(self.api, repo, grant["url"], account, self._time())
            if witness != (grant["witness"], grant["expires"]):
                raise ValueError("Grant changed. Verify the current permission")
            label = f"{account}:{plan['branch']}"
            with self._db() as db:
                if self._grant(db, project) != grant or self._time().date() != day:
                    raise ValueError("Policy or UTC day changed. Recheck")
                known = db.execute(
                    "SELECT number FROM publications WHERE project=? AND created=?",
                    (project, day.isoformat()),
                )
                confirmed = {r["number"] for r in known}
                if not confirmed.issubset(live):
                    raise ValueError(
                        "GitHub listing lacks a confirmed PR. Wait for reconciliation"
                    )
                local = db.execute(
                    "SELECT count(*) FROM reservations WHERE project=? AND day=?",
                    (project, day.isoformat()),
                ).fetchone()[0]
                left = grant["cap"] - len(live) - local
                if left <= 0:
                    raise ValueError("Daily project cap reached")
                if db.execute(
                    "SELECT 1 FROM publications WHERE project=? AND candidate=?",
                    (project, candidate),
                ).fetchone():
                    raise ValueError("This issue has already been submitted")
                if db.execute(
                    "SELECT 1 FROM reservations WHERE project=? AND (candidate=? OR head=? OR digest=?)",
                    (project, candidate, ident["head"], ident["patch_sha256"]),
                ).fetchone():
                    raise ValueError(
                        "Existing offline reservation. Resolve the prior submission first"
                    )
                if not submit:
                    return dict(
                        status="preview",
                        project=project,
                        remaining=left,
                        day_utc=day.isoformat(),
                        head=ident["head"],
                    )
                db.execute(
                    "INSERT INTO publications VALUES(?,?,?,?,?,?,?,NULL,NULL,?)",
                    (
                        project,
                        candidate,
                        ident["head"],
                        ident["patch_sha256"],
                        label,
                        plan["base_branch"],
                        self._time().isoformat(),
                        ident["base"],
                    ),
                )
            # Persist the intent before the only network write. A timeout retains the hold.
            with self._db() as db:
                self._check(repo, number)
                if self._grant(db, project) != grant or self._time().date() != day:
                    raise ValueError(
                        "Submission on hold. Reconcile after policy or UTC day changed"
                    )
                row = db.execute(
                    "SELECT * FROM publications WHERE project=? AND number IS NULL",
                    (project,),
                ).fetchone()
                data = dict(
                    base=plan["base_branch"],
                    head=source,
                    title=plan["title"],
                    body=plan["approved_body"],
                )
                item = self.api.create_pull(repo, data)
                return self._complete(db, project, row, item, account)

    def reconcile(self, project, *, confirm_absent=None):
        project = project_url(project)
        repo = _repo(project)
        with self._lock(project):
            with self._db() as db:
                row = db.execute(
                    "SELECT * FROM publications WHERE project=? AND number IS NULL",
                    (project,),
                ).fetchone()
            if not row:
                return dict(status="clear", project=project)
            account = self.api.viewer_login()
            if row["branch"].split(":")[0].lower() != account.lower():
                raise ValueError("Reconcile with the original publishing account")
            matches = list(_pages(self.api, repo, state="all", head=row["branch"]))
            with self._db() as db:
                if len(matches) == 1:
                    return self._complete(db, project, row, matches[0], account)
                if matches:
                    raise ValueError(
                        "Ambiguous remote branch history. Keep publication on hold"
                    )
                if confirm_absent == row[
                    "head"
                ] and self._time() - datetime.fromisoformat(
                    row["started"]
                ) >= timedelta(minutes=10):
                    db.execute(
                        "DELETE FROM publications WHERE project=? AND head=? AND number IS NULL",
                        (project, confirm_absent),
                    )
                    return dict(status="cleared_by_operator", project=project)
                return dict(
                    status="uncertain",
                    project=project,
                    head=row["head"],
                    branch=row["branch"],
                )
