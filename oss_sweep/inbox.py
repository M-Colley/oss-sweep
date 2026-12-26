"""Write a standalone HTML snapshot of pull requests that need attention."""

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from pathlib import Path
import re

from .alerts import AlertStore, repeated_feedback
from .github import validate_repo


_KINDS = {
    "revert": ("Linked revert", "merged", ""),
    "regression": ("Possible regression", "merged", ""),
    "changes": ("Changes requested", "maintainer", "/files"),
    "discussion": ("Maintainer comment", "maintainer", ""),
    "conflict": ("Merge conflict", "conflicts", ""),
    "ci": ("Failed checks", "checks", "/checks"),
}
_GROUPS = {
    "merged": "After merge",
    "maintainer": "Maintainer follow-ups",
    "conflicts": "Merge conflicts",
    "checks": "Failed checks",
}
_KEY = re.compile(
    r"(github|merged):([a-z0-9-]{1,39}):([^:#]+)#([1-9][0-9]{0,18}):([a-z]+)"
)
_PR_URL = re.compile(
    r"(https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]{0,18}))(/files|/checks)?"
)

_STYLE = """
:root{color-scheme:light;font-family:system-ui,sans-serif;color:#182f26;background:#f1f6f2}
*{box-sizing:border-box}
body{margin:0;line-height:1.55}
main{max-width:67rem;margin:auto;padding:clamp(.85rem,3vw,2.5rem)}
[hidden]{display:none!important}
.masthead{border-radius:1.1rem;padding:clamp(1.2rem,4vw,2.5rem);background:#14362b;color:#f6fff8}
.product{font-size:.875rem;letter-spacing:.04em;font-weight:650;color:#8bf5b6;margin:0}
h1{font-size:clamp(2rem,5vw,3.4rem);line-height:1.12;letter-spacing:-.045em;margin:.4rem 0 .65rem}
.updated{color:#d4e9dc;margin:0}
.metrics{margin:1.5rem 0 0;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.65rem}
.metric{padding:.75rem .95rem;background:#204438;border:1px solid #456959;border-radius:.65rem}
.metric dt{font-size:.88rem;color:#d4e9dc}
.metric dd{margin:.1rem 0 0;font-size:1.24rem;font-weight:680;color:#8bf5b6}
.controls{display:grid;grid-template-columns:minmax(0,2fr) minmax(11rem,1fr);gap:.75rem;margin:1.4rem 0 .75rem}
label{display:block;font-size:.9rem;font-weight:650;margin-bottom:.3rem}
input,select,button{font:inherit;color:inherit}
input,select{width:100%;min-height:2.8rem;background:#fff;border:1px solid #8ea69a;border-radius:.55rem;padding:.5rem .8rem}
.result-bar{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.35rem .75rem;margin:.75rem 0 1.25rem}
.results{color:#405a4d;font-size:.92rem;margin:0}
.group{margin:1.25rem 0 1.65rem}
.group h2{font-size:1.17rem;margin:0 0 .55rem}
.group h2::before{content:"";display:inline-block;width:.55rem;height:.55rem;background:#267958;border-radius:50%;margin:0 .55rem .12rem 0}
.pr{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:.75rem;border:1px solid #c5d9cf;border-radius:.7rem;padding:.78rem .95rem;background:#fff;margin:.45rem 0;content-visibility:auto;contain-intrinsic-size:auto 3.6rem}
.pr h3{font-size:1rem;margin:0;overflow-wrap:anywhere}
a{color:#164c37;text-underline-offset:.22em}
a:hover{text-decoration-thickness:2px}
.number{color:#385d4e;font-size:.9rem;white-space:nowrap}
.conditions{display:flex;flex-wrap:wrap;gap:.35rem;list-style:none;margin:0;padding:0}
.condition{display:inline-block;background:#e9f2ee;border-radius:.4rem;padding:.22rem .52rem;font-size:.85rem;font-weight:600}
.condition[data-kind="changes"],.condition[data-kind="discussion"]{background:#b5f7ce;color:#204535}
.pagination{display:flex;align-items:center;gap:.45rem}
button{padding:.52rem .9rem;border:1px solid #8ea69a;border-radius:.55rem;background:#fff;cursor:pointer}
button:hover:enabled{background:#d7f7e4}
button:disabled{opacity:.55;cursor:default}
:focus-visible{outline:3px solid #15744d;outline-offset:3px}
.worker-note,.empty{border:1px solid #c5d9cf;border-radius:.7rem;padding:1rem;background:#fff}
@media(max-width:41rem){.controls,.pr{grid-template-columns:1fr}.metrics{grid-template-columns:1fr}.condition{padding:.38rem .55rem}}
@media(forced-colors:active){.condition,.metric,.pr{border:1px solid CanvasText}}
"""

_SCRIPT = r"""
(() => {
  const search = document.getElementById("search");
  const kind = document.getElementById("kind");
  const results = document.getElementById("results");
  const empty = document.getElementById("no-matches");
  const pagination = document.getElementById("pagination");
  const previous = document.getElementById("previous");
  const next = document.getElementById("next");
  const groups = Array.from(document.querySelectorAll("[data-group]"));
  const cards = Array.from(document.querySelectorAll("[data-pr]"), node => ({
    node,
    group: node.parentElement,
    text: node.dataset.search,
    types: node.dataset.types.split(" ")
  }));
  const pageSize = 50;
  let page = 0;
  let frame = 0;

  function refresh() {
    const words = search.value.trim().toLowerCase().split(/\s+/);
    const matches = cards.filter(card =>
      (!kind.value || card.types.includes(kind.value)) &&
      words.every(word => card.text.includes(word))
    );
    const pageCount = Math.max(1, Math.ceil(matches.length / pageSize));
    page = Math.min(page, pageCount - 1);
    const start = page * pageSize;
    const visible = new Set(matches.slice(start, start + pageSize));
    const shownGroups = new Set();
    for (const card of cards) {
      const shown = visible.has(card);
      if (card.node.hidden === shown) card.node.hidden = !shown;
      if (shown) shownGroups.add(card.group);
    }
    for (const group of groups) group.hidden = !shownGroups.has(group);
    previous.disabled = page === 0;
    next.disabled = page + 1 === pageCount;
    pagination.hidden = pageCount <= 1;
    empty.hidden = matches.length > 0 || cards.length === 0;
    results.textContent = matches.length > 1
      ? `Showing ${start + 1} to ${Math.min(start + pageSize, matches.length)} of ${matches.length.toLocaleString()} pull requests`
      : matches.length === 1 ? "1 pull request" : "0 pull requests";
  }

  function filterChanged() {
    page = 0;
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(refresh);
  }

  search.addEventListener("input", filterChanged);
  kind.addEventListener("change", filterChanged);
  previous.addEventListener("click", () => { page--; refresh(); results.focus(); });
  next.addEventListener("click", () => { page++; refresh(); results.focus(); });
  document.getElementById("controls").hidden = cards.length === 0;
  refresh();
})();
"""


def _pr_groups(alerts, account=None):
    pulls = {}
    worker_count = 0
    for alert in alerts:
        key = alert["key"]
        if key.startswith("worker:"):
            worker_count += 1
            continue
        url = alert.get("url") or ""
        identity = _KEY.fullmatch(key)
        link = _PR_URL.fullmatch(url)
        if not identity or not link:
            continue
        scope, login, repo, number, kind = identity.groups()
        if account and login != account.lower():
            continue
        base, linked_repo, linked_number, suffix = link.groups()
        try:
            validate_repo(linked_repo)
        except ValueError:
            continue
        if (
            repo != linked_repo.lower()
            or linked_number != number
            or kind not in _KINDS
            or (scope == "merged") != (_KINDS[kind][1] == "merged")
            or (suffix or "") != _KINDS[kind][2]
        ):
            continue
        pull = pulls.setdefault((repo, number), (linked_repo, base, {}))
        alert_id = alert.get("id") if scope == "merged" else None
        pull[2].setdefault(kind, (url, alert_id if type(alert_id) is int else None))

    groups = {group: [] for group in _GROUPS}
    for (_, number), (repo, base, active) in pulls.items():
        ordered = [kind for kind in _KINDS if kind in active]
        group = _KINDS[ordered[0]][1]
        groups[group].append(_card(repo, number, base, ordered, active))
    return groups, worker_count


def _card(repo, number, base, kinds, active):
    label = f"{repo} #{number}"
    search = " ".join(
        (
            label.lower(),
            f"{repo.lower()}#{number}",
            base.lower(),
            *(_KINDS[k][0].lower() for k in kinds),
        )
    )
    conditions = "".join(
        f'<li><a class="condition" data-kind="{kind}" href="{escape(active[kind][0])}" '
        f'rel="noreferrer" aria-label="{escape(_KINDS[kind][0] + " on " + label)}">'
        f"{_KINDS[kind][0]}{f' · ID {active[kind][1]}' if active[kind][1] else ''}</a></li>"
        for kind in kinds
    )
    return (
        f'<article class="pr" data-pr data-search="{escape(search)}" data-types="{" ".join(kinds)}">'
        f'<h3><a href="{escape(base)}" rel="noreferrer">{escape(repo)} '
        f'<span class="number">#{number}</span></a></h3>'
        f'<ul class="conditions" aria-label="Active conditions">{conditions}</ul></article>'
    )


def _timestamp(summary):
    value = summary.get("timestamp")
    moment = datetime.now(UTC)
    if isinstance(value, str) and len(value) <= 64:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                moment = parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return (
        f'<time datetime="{moment.isoformat(timespec="seconds")}">'
        f"{moment:%Y-%m-%d %H:%M:%S} UTC</time>"
    )


def _source_hash(text):
    return b64encode(sha256(text.encode("utf-8")).digest()).decode("ascii")


def write_inbox(
    state: Path, destination: Path, summary: dict, *, require_account=False
) -> None:
    from .cli import _atomic_write

    unavailable = require_account and not summary.get("account")
    alerts = [] if unavailable else AlertStore(state).list(active_only=True)
    groups, workers = _pr_groups(alerts, summary.get("account"))
    repeated = []
    for repo, members in repeated_feedback(alerts, summary.get("account")):
        links = " ".join(
            f'<a href="https://github.com/{escape(repo)}/pull/{number}" rel="noreferrer">#{number}</a>'
            for number in sorted(members.values())
        )
        repeated.append(
            f"<p><strong>{escape(repo)}</strong> · Same request on {len(members)} PRs · {links}</p>"
        )
    digest = (
        '<aside class="worker-note"><strong>Repeated reviewer feedback</strong>'
        + "".join(repeated)
        + "</aside>"
        if repeated
        else ""
    )
    count = sum(map(len, groups.values()))
    result_count = (
        f"{count:,} pull request" if count == 1 else f"{count:,} pull requests"
    )
    checked = summary.get("checked")
    checked = f"{checked:,}" if type(checked) is int and checked >= 0 else "Unavailable"
    errors = summary.get("errors", [])
    if isinstance(errors, (list, tuple)):
        errors = len(errors)
    errors = f"{errors:,}" if type(errors) is int and errors >= 0 else "Unavailable"
    status = "Complete" if summary.get("complete") is True else "In progress"
    sections = "\n".join(
        f'<section class="group" data-group aria-labelledby="{group}-heading">'
        f'<h2 id="{group}-heading">{name}</h2>\n'
        + "\n".join(groups[group])
        + "</section>"
        for group, name in _GROUPS.items()
        if groups[group]
    )
    if groups["merged"]:
        sections = (
            '<p class="worker-note">After checking a post-merge report, run '
            "<code>oss-sweep alerts --acknowledge ID</code> with the same state directory. "
            "The next scan refreshes this page.</p>" + sections
        )
    options = "".join(
        f'<option value="{kind}">{name}</option>'
        for kind, (name, _, _) in _KINDS.items()
    )
    worker_notice = (
        f'<aside class="worker-note"><strong>Worker alerts ({workers:,})</strong> '
        "Run <code>python -m oss_sweep alerts</code> for details.</aside>"
        if workers
        else ""
    )
    empty = (
        '<p class="empty">You have no active pull request alerts.</p>'
        if not count
        else ""
    )
    if unavailable:
        empty = '<p class="empty">GitHub account unavailable. Sign in and run the monitor again.</p>'
        status = "Unavailable"
    policy = (
        "default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"style-src 'sha256-{_source_hash(_STYLE)}'; script-src 'sha256-{_source_hash(_SCRIPT)}'"
    )
    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<title>Pull request inbox | OSS Sweep</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<header class="masthead">
<p class="product">OSS Sweep</p>
<h1>Pull request inbox</h1>
<p class="updated">Updated {_timestamp(summary)}</p>
<dl class="metrics">
<div class="metric"><dt>Open PRs checked</dt><dd>{checked}</dd></div>
<div class="metric"><dt>Open inventory</dt><dd>{status}</dd></div>
<div class="metric"><dt>Scan errors</dt><dd>{errors}</dd></div>
</dl>
</header>
{digest}
<div id="controls" class="controls" role="search" aria-label="Filter pull requests" hidden>
<div><label for="search">Find a pull request</label><input id="search" type="search"
 placeholder="Repository or PR number" autocomplete="off"></div>
<div><label for="kind">Alert type</label><select id="kind"><option value="">All alerts</option>{options}</select></div>
</div>
<div class="result-bar">
<p id="results" class="results" role="status" tabindex="-1">{result_count}</p>
<nav id="pagination" class="pagination" aria-label="Pull request pages" hidden>
<button id="previous" type="button">Previous page</button>
<button id="next" type="button">Next page</button>
</nav>
</div>
{empty}
{sections}
<p id="no-matches" class="empty" hidden>No pull requests match your filters.</p>
{worker_notice}
</main>
<script>{_SCRIPT}</script>
</body>
</html>
"""
    _atomic_write(destination, document)
