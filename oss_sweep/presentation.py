"""Human-readable CLI output. Structured JSON is handled separately by the CLI."""

from decimal import Decimal, InvalidOperation
import re
import unicodedata


_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[@-_]")
_PRIVATE = re.compile(r"secret|password|credential|authorization|api_?key|(?:^|_)token(?:_|$)")
_HIDDEN = {"content", "source", "unified_diff", "messages", "raw_text", "schema_version", "base_sha"}
_CLI = "python -m oss_sweep"
_LIST_LIMIT = 20


def _secret_key(key):
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower().replace("-", "_")
    return bool(_PRIVATE.search(name))


def _text(value, limit=500):
    if value is None:
        return "unavailable"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if not isinstance(value, (str, int, float, Decimal)):
        return "[details omitted]"
    text = _ANSI.sub("", str(value))
    text = "".join(" " if char.isspace() else char for char in text
                   if not unicodedata.category(char).startswith("C") or char.isspace())
    text = " ".join(text.split())
    text = re.sub(r"\b(?:sk-[\w-]{8,}|gh[pousr]_[\w]{8,}|github_pat_[\w]{8,})\b", "[redacted]", text)
    return text if len(text) <= limit else text[:max(0, limit - 3)] + "..."


def _safe(data):
    secrets = set()

    def collect(item, private=False, depth=0):
        if depth > 10:
            return
        if isinstance(item, dict):
            for key, value in item.items():
                collect(value, private or _secret_key(key), depth + 1)
        elif isinstance(item, list):
            for value in item:
                collect(value, private, depth + 1)
        elif private and isinstance(item, str) and item:
            secrets.add(item)

    def clean(item, depth=0):
        if depth > 10:
            return "[details omitted]"
        if isinstance(item, dict):
            return {clean(str(key), depth + 1): clean(value, depth + 1) for key, value in item.items() if not _secret_key(key)}
        if isinstance(item, list):
            return [clean(value, depth + 1) for value in item]
        if isinstance(item, str):
            for secret in sorted(secrets, key=len, reverse=True):
                item = item.replace(secret, "[redacted]")
            return _text(item, 2000)
        return item

    collect(data)
    return clean(data)


def _number(value):
    return f"{value:,}" if type(value) is int else _text(value)


def _assignee_status(assignees):
    if assignees is None:
        return "assignment unknown"
    total = assignees["total"]
    if total == 0:
        status = "unassigned"
    elif total <= 2:
        status = "assigned to " + ", ".join(_text(login) for login in assignees["logins"])
    else:
        status = _number(total) + " assignees"
    return status + (" (cached)" if assignees["source"] == "cache" else "")


def _money(value):
    try:
        amount = Decimal(str(value)) / 1000000
        if not amount.is_finite() or abs(amount) > 10**18:
            return "unavailable"
        text = format(amount, ",.6f").rstrip("0").rstrip(".")
        return "$" + (text + ".00" if "." not in text else text + "0" if len(text.rsplit(".", 1)[1]) == 1 else text)
    except (ValueError, InvalidOperation):
        return "unavailable"


def _next(data, default):
    return "Next: " + _text(data.get("next_command") or default, 1200)


def _path(data, key, label=None):
    return [f"{label or key.replace('_', ' ').capitalize()}: {_text(data[key], 1200)}"] if data.get(key) else []


def _quoted(value):
    return '"' + _text(value, 1000).replace('"', '') + '"'


def _usage(usage):
    if not isinstance(usage, dict):
        return ["Usage: not reported."]
    if usage.get("tracked") is False:
        return ["Usage: external model usage is untracked by this ledger."]
    parts = []
    if "total_tokens" in usage:
        parts.append(_number(usage["total_tokens"]) + " tokens")
    if "microusd" in usage:
        parts.append(_money(usage["microusd"]) + " estimated")
    lines = ["Usage: " + (", ".join(parts) or "not reported") + "."]
    if "unknown" in str(usage.get("accounting", "")):
        lines.append("Actual usage is unknown; the full reservation was charged conservatively.")
    if usage.get("overrun"):
        lines.append("Reported usage exceeded the reservation. Review the budget before another request.")
    return lines


def _budget(data):
    lines = ["Local weekly budget (Monday 00:00 UTC)"]
    if data.get("period_start"):
        lines.append(f"Period: {_text(data['period_start'])} to {_text(data.get('period_end'))}")
    lines.append(f"{'Resource':<12}{'Used':>16}{'Reserved':>16}{'Remaining':>16}{'Limit':>16}")
    for key, label in (("tokens", "Tokens"), ("microusd", "USD"), ("jobs", "Jobs")):
        values = [data.get(group, {}).get(key) for group in ("used", "reserved", "remaining", "caps")]
        formatter = _money if key == "microusd" else _number
        lines.append(f"{label:<12}" + "".join(f"{formatter(value):>16}" for value in values))
    outstanding = data.get("outstanding_reservations", [])
    if outstanding:
        lines.append(f"Outstanding requests: {len(outstanding)}; their reservations remain charged.")
    lines.append("This ledger covers this tool's requests, independently of provider subscription limits.")
    return lines


def _fallback(data, depth=0):
    lines = []
    for key, value in data.items():
        if key in _HIDDEN or (depth == 0 and key == "status"):
            continue
        label = _text(key.replace("_", " ").capitalize())
        if isinstance(value, dict) and depth < 3:
            nested = _fallback(value, depth + 1)
            if nested:
                lines += [label + ":"] + ["  " + line for line in nested]
        elif isinstance(value, list):
            lines.append(label + ":")
            for item in value[:10]:
                nested = _fallback(item, depth + 1) if isinstance(item, dict) and depth < 3 else [_text(item)]
                lines += ["  " + line for line in nested]
            if len(value) > 10:
                lines.append("  Additional entries omitted.")
        else:
            lines.append(label + ": " + _text(value))
    return lines


def _counts(data):
    counts = data.get("counts")
    if isinstance(counts, dict) and counts:
        active = [(key, value) for key, value in counts.items() if value != 0]
        if not active:
            return ["Queue is empty."]
        return ["Queue: " + ", ".join(_text(key.replace("_", " ")) + " " + _number(value) for key, value in active)]
    return []


def _task_name(item):
    identity = item.get("id") or item.get("task_id")
    repository = item.get("repository")
    if identity and repository and identity != repository:
        return _text(identity, 80) + " | " + _text(repository, 120)
    return _text(identity or repository or "Task", 160)


def _action(check):
    value = check.get("next_command") or check.get("next_step")
    return re.sub(r"^(?:Run|Next):\s*", "", _text(value, 1200)) if value else None


def _repository_rows(repositories):
    lines = [f"  {index}. {_text(repository, 160)}" for index, repository in enumerate(repositories[:_LIST_LIMIT], 1)]
    if len(repositories) > _LIST_LIMIT:
        lines.append(f"  {len(repositories) - _LIST_LIMIT} more repositories; use --json for all entries.")
    return lines


def _manifest_lines(files):
    paths = [item.get("path", "") if isinstance(item, dict) else item for item in files]
    names = ", ".join(_text(path, 100) for path in paths[:5])
    if len(paths) > 5:
        names += f", ... ({len(paths) - 5} more)"
    return ["  Selected manifests/files: " + names] if names else []


def _campaign_lines(data):
    tasks, failures, skipped = data.get("tasks", []), data.get("failures", []), data.get("skipped", [])
    preview = data.get("dry_run") is True
    title = "Dependency upgrade" if data.get("status") == "upgrade_prepared" else "Maintenance campaign"
    lines = ["Zero model calls; no inference usage.", title + (" preview." if preview else " prepared locally.")]
    repositories = {item.get("repository") for item in tasks + failures + skipped if isinstance(item, dict) and item.get("repository")}
    lines.append(f"Selected repositories: {len(repositories)}; task(s): {len(tasks)}.")
    queued = [item for item in tasks if isinstance(item, dict) and isinstance(item.get("queue"), dict) and item["queue"].get("id")]
    if preview:
        lines.append("Preview only; task files were not saved or queued.")
    elif queued:
        lines.append(f"Saved {len(tasks)} local task(s); {len(queued)} queue entry/entries returned.")
    else:
        lines.append(f"Saved {len(tasks)} local task(s); not added to the worker queue.")
    if data.get("using_default_limits"):
        lines.append("Using the default source limits.")
    for index, task in enumerate(tasks[:_LIST_LIMIT], 1):
        if not isinstance(task, dict):
            continue
        label = _task_name(task)
        if task.get("kind"):
            label += " | " + _text(task["kind"]).replace("-", " ")
        if task.get("target"):
            label += " | target " + _text(task["target"], 80)
        if task.get("base_branch"):
            label += " | base branch " + _text(task["base_branch"], 255)
        lines.append(f"{index}. {label}")
        lines += _manifest_lines(task.get("files", []))
        if task.get("task"):
            lines += ["  " + line for line in _path(task, "task", "Planned output" if preview else "Task file")]
        if not preview and task in queued:
            entry = task["queue"]
            lines.append("  Queue: " + _text(entry.get("status", "unknown")) + " | " + _text(entry["id"], 80) + (" (already present)" if entry.get("already_present") else ""))
        if task.get("dependency_count") is not None:
            lines.append("  Declared dependencies: " + _number(task["dependency_count"]) + ".")
        checks = task.get("registry_checks")
        if isinstance(checks, list):
            lines.append(f"  Registry metadata checks: {len(checks)}; installs and tests remain unverified.")
            for check in checks[:3]:
                if isinstance(check, dict):
                    name = check.get("package") or check.get("name") or check.get("dependency") or "Dependency"
                    latest = check.get("latest") or check.get("latest_version")
                    detail = ("latest " + _text(latest, 80)) if latest else _text(check.get("status", "unverified"), 100)
                    lines.append("    " + _text(name, 100) + ": " + detail)
        elif checks is not None:
            lines.append("  Registry metadata checks: " + _number(checks) + ".")
        if task.get("unverified_count"):
            lines.append("  Unverified dependency entries: " + _number(task["unverified_count"]) + ".")
        hints = task.get("hints", [])
        if isinstance(hints, list) and hints:
            lines.append("  Note: " + _text(hints[0], 180))
    if len(tasks) > _LIST_LIMIT:
        lines.append(f"{len(tasks) - _LIST_LIMIT} more tasks; use --json for all entries.")
    if failures:
        lines.append(f"Preparation failures: {len(failures)}")
        for failure in failures[:_LIST_LIMIT]:
            if isinstance(failure, dict):
                lines.append("  " + _text(failure.get("repository"), 160) + ": " + _text(failure.get("error"), 250))
        if len(failures) > _LIST_LIMIT:
            lines.append(f"  {len(failures) - _LIST_LIMIT} more failures; use --json for all entries.")
        lines.append("Resolve each reported error before retrying the failed repository by name.")
    if skipped:
        lines.append(f"Repositories skipped without queueing work: {len(skipped)}")
        for item in skipped[:_LIST_LIMIT]:
            lines.append("  " + _text(item.get("repository"), 160) + ": " + _text(item.get("reason"), 250))
    if not tasks and not failures and not skipped:
        lines.append("No repositories selected. Add a group entry or supply explicit repositories.")
    lines.append("No repository code, builds, tests, or benchmarks were run.")
    lines.append(_next(data, _CLI + " queue" if queued and not preview else _CLI + " upgrade-libs --help"))
    return lines


def _pr_feedback(data):
    coverage = "complete" if data["complete"] else "partial"
    requests = data["requests"]
    lines = [f"PR feedback for {data['author']} in {data['repository']} ({coverage})",
             f"GitHub requests used {requests['used']} of {requests['limit']}."]
    if requests["stop_reason"]:
        lines.append(requests["stop_reason"])
    if "selection" in data:
        selection = data["selection"]
        numbers = ", ".join(f"#{number}" for number in selection["numbers"])
        lines.append(f"Selected pull requests {numbers}.")
        for failure in selection["errors"]:
            lines.append(f"#{failure['number']} could not be read. {_text(failure['error'])}")
    else:
        search = data["search"]
        if "error" in search:
            lines.append("GitHub search did not return a page.")
            return lines
        lines.append(
            f"Search page {search['page']} reports {search['total_matches']} matching pull requests in GitHub's index."
        )
        lines.append(search["coverage"])
        for match in search["skipped_author_matches"]:
            lines.append(f"Skipped #{match['number']} by {match['author']}. {match['url']}")
        if search["incomplete_results"]:
            lines.append("GitHub reported incomplete search results.")
        if search["next_page"] is not None:
            lines.append(f"Read the next search page with --page {search['next_page']} and the same --limit.")
        elif search["total_matches"] > search["cap"]:
            lines.append("GitHub's search cap leaves some pull requests outside this read.")
    for pr in data["pull_requests"]:
        state = "merged" if pr["merged"] else pr["state"]
        lines.append(f"#{pr['number']} {pr['title']} ({state}) {pr['url']}")
        if pr["title_truncated"]:
            lines.append("  The title is shortened. Open the pull request for the full text.")
        for name, source in pr["feedback"].items():
            if "unread" in source:
                lines.append(f"  {name.capitalize()} unread.")
                continue
            label = "read" if source["complete"] else "partially read"
            lines.append(f"  {name.capitalize()} {label}, {len(source['items'])} entries")
            if "error" in source:
                lines.append("    " + _text(source["error"]))
            elif source["next_page"] is not None:
                lines.append("    More pages remain. Increase --max-pages or open the pull request.")
            for item in source["items"][:_LIST_LIMIT]:
                author = item.get("author") or "Unknown author"
                state = " [" + item["state"] + "]" if "state" in item else ""
                path = " (" + item["path"] + ")" if "path" in item else ""
                stamp = item.get("submitted_at") or item.get("created_at")
                lines.append(f"    {author}{state}{path} {stamp} {item['url']}")
                if item["body"]:
                    lines.append("      " + item["body"])
                if item["body_truncated"] or item.get("path_truncated"):
                    lines.append("      Text shortened. Open the entry to read it in full.")
            if len(source["items"]) > _LIST_LIMIT:
                lines.append("    Use --json for the remaining fetched entries.")
    return lines


_CI_LEGEND = ("Verdicts: added_lines = warning or failure annotation on a line the PR added; "
              "also_fails_on_base = also fails on the base branch; compare details before dismissing; "
              "unchanged_lines_only = only warnings on lines the PR did not add; "
              "stale_pr_run = passes on the base branch in a run that finished after this failure; update the branch or rerun first; "
              "only_on_pr = passes on the base branch; "
              "fails_on_peer_prs = fails on most of the compared PRs by other authors, and on at least two; compare details before dismissing; "
              "workflow_fails_on_base = a check of the same workflow fails on the base branch; compare details before dismissing; "
              "no_baseline = none of these; read the log.")


def _ci_peers(peers):
    numbers = "; ".join(
        f"{outcome} " + ", ".join(f"#{_text(number)}" for number in peers[outcome])
        for outcome in ("failing", "passing") if peers[outcome]
    )
    if not numbers:
        return "no recent result"
    failing = len(peers["failing"])
    return f"{failing} of {failing + len(peers['passing'])} fail ({numbers})"


def _ci_triage_lines(data):
    lines = []
    for report in data.get("reports", []):
        if "error" in report:
            lines.append(_text(report.get("pr")) + ": error: " + _text(report["error"]))
            continue
        base = report.get("base", {})
        lines.append(f"{_text(report.get('pr'))} (head {_text(report.get('head'))[:7]}, base {_text(base.get('ref'))}@{_text(base.get('sha'))[:7]}, "
                     f"{_text(report.get('pending'))} pending checks)")
        for item in report.get("failing", []):
            counts = item.get("annotations", {})
            note = " possibly truncated" if item.get("possibly_truncated") else ""
            matched = f" ({_text(item['base_match'])} @{_text(item.get('base_commit'))[:7]})" if item.get("base_match") else ""
            details = ""
            if item.get("verdict") == "stale_pr_run":
                details = f" | failed {_text(item.get('completed_at'))}, base passed {_text(item.get('base_completed_at'))}"
            if item.get("peers"):
                details += " | peers: " + _ci_peers(item["peers"])
            lines.append("  " + _text(item.get("verdict")) + " | " + _text(item.get("name")) + " | base: " + _text(item.get("base_conclusion")) + matched + details
                         + " | annotations: " + (", ".join(f"{key} {_text(counts[key])}" for key in ("added", "unchanged", "outside", "unknown", "generic", "notice")
                                                       if counts.get(key)) or "none") + note)
        workflow_labels = {"startup_failure": "Workflow startup failure", "action_required": "Workflow requires action"}
        for item in report.get("workflow_attention", []):
            label = workflow_labels[item["conclusion"]]
            lines.append(f"  {label} | {_text(item.get('name'))} | {_text(item.get('url'))}")
        if not report.get("failing") and not report.get("workflow_attention"):
            lines.append("  No failing checks.")
        lines += ["  Warning: " + _text(warning) for warning in report.get("warnings", [])]
    lines.append(_CI_LEGEND)
    return lines


def render(data: dict) -> str:
    """Render concise status messages without credentials, source dumps, or ANSI."""
    if not isinstance(data, dict):
        return _text(data)
    data = _safe(data)
    status = data.get("status", "")
    lines = []
    if status == "inbox" or "alerts" in data and "checked" in data:
        alerts = data["alerts"]
        lines = [f"Intervention inbox ({len(alerts)})"]
        if "checked" in data:
            lines.append(f"Checked {data['checked']} PRs. New alerts: {len(alerts)}.")
            if not data.get("complete"):
                lines.append("Coverage incomplete. Run monitor again to continue.")
        for item in alerts[:50]:
            lines.append(_text(item["message"]) + (" " + _text(item["url"]) if item.get("url") else ""))
        if len(alerts) > 50:
            lines.append("Use --json to see every alert.")
        lines.extend(_text(error) for error in data.get("errors", []))
    elif status == "pr_feedback_checked":
        lines = _pr_feedback(data)
    elif status == "pr_search_checked":
        lines = [f"PR search for {data['phrase']!r} in {data['repository']}",
                 f"Search page {data['page']}. GitHub reports {data['total_matches']} matches.",
                 data["coverage"]]
        lines.extend(f"#{item['number']} {item['title']} ({item['state']}) {item['url']}"
                     for item in data["pull_requests"])
        if data["incomplete_results"]:
            lines.append("GitHub reported incomplete search results.")
        if data["next_page"] is not None:
            lines.append(f"Read the next page with --page {data['next_page']} and the same --limit.")
        elif data["total_matches"] > 1000:
            lines.append("Use a narrower phrase to inspect results beyond GitHub's 1000-result search cap.")
    elif status == "ci_triage":
        lines = _ci_triage_lines(data)
    elif status == "skill_installed":
        lines = ["OSS Sweep skill installed for " + _text(data.get("agent", "your agent")) + "."]
        lines += _path(data, "destination", "Skill folder") + _path(data, "workspace", "Shared workspace")
        lines.append("Invoke: " + _text(data.get("invocation", "$oss-sweep")))
        lines.append("If it is not listed, refresh the host's skills or start a new agent session.")
        lines.append("Reviews use the current agent by default; no additional model API key is needed.")
    elif status == "skill_package":
        lines = ["Reusable OSS Sweep skill"] + _path(data, "source", "Source skill")
        lines += _path(data, "destination", "Install location")
        lines.append("Installed: " + _text(data.get("installed")) + ".")
        lines.append("Invoke in your agent: " + _text(data.get("invocation", "$oss-sweep")) if data.get("installed")
                     else _next(data, _CLI + " skill install"))
    elif status == "initialized":
        lines = ["OSS Sweep is ready to configure."] + _path(data, "config")
        lines += ["Try the synthetic example without model calls:", _CLI + " demo", _next(data, _CLI + " doctor")]
    elif status == "configured":
        lines = ["Configuration updated."] + _path(data, "config")
        provider = data.get("provider")
        if isinstance(provider, dict):
            provider = provider.get("kind")
        if provider:
            lines.append("Provider: " + _text(provider) + (" / " + _text(data["model"]) if data.get("model") else ""))
        lines.append("No inference requested.")
        lines.append(_next(data, _CLI + " doctor"))
    elif status == "demo_ready":
        lines = ["Synthetic demo ready. Zero model calls; no inference usage."]
        for key in ("task", "result", "report", "diff"):
            lines += _path(data, key)
        checked = data.get("diff_check")
        if isinstance(checked, dict):
            label = {"matches_snapshot": "old text matches the synthetic snapshot", "no_patch": "no patch proposed", "invalid": "invalid"}.get(checked.get("status"), "not available")
            lines.append("Demo patch check: " + label + ".")
        lines.append("This example does not validate a real repository or run tests.")
        command = (_CLI + " import-result " + _quoted(data["task"]) + " --result " + _quoted(data["result"])) if not data.get("report") and data.get("task") and data.get("result") else _CLI + " doctor"
        lines.append(_next(data, command))
    elif status == "dry_run":
        estimate = data.get("reservation_estimate", {})
        lines = ["Review estimate only. Zero model calls; nothing charged.",
                 "Provider: " + _text(data.get("provider")) + (" / " + _text(data["model"]) if data.get("model") else ""),
                 f"Reservation: {_number(estimate.get('tokens'))} tokens, {_money(estimate.get('microusd'))}, {_number(estimate.get('jobs', 1))} job(s).",
                 "Fits remaining budget: " + _text(data.get("would_fit_budget")) + "."]
        if isinstance(data.get("budget"), dict):
            lines += [""] + _budget(data["budget"])
        lines.append(_next(data, _CLI + " doctor"))
    elif status == "task_prepared":
        lines = ["Task prepared for " + _text(data.get("repository")) + "."]
        if data.get("base_branch"):
            lines.append("Base branch " + _text(data["base_branch"], 255))
        if data.get("target"):
            lines.append("Target: " + _text(data["target"]))
        files = data.get("files", [])
        paths = [item.get("path", "") if isinstance(item, dict) else item for item in files]
        lines.append(f"Selected source files: {len(files)}" + (" (" + ", ".join(_text(path, 80) for path in paths[:5]) + (", ..." if len(paths) > 5 else "") + ")" if paths else ""))
        lines += _path(data, "task")
        if data.get("omitted_count") or data.get("tree_truncated"):
            lines.append("Source coverage is partial; inspect omitted files before drawing conclusions.")
        lines.append("Tests and builds have not run.")
        lines.append(_next(data, _CLI + " review " + _quoted(data["task"]) + " --dry-run" if data.get("task") else _CLI + " doctor"))
    elif status == "task_exported":
        lines = ["Prompt exported for your external model."] + _path(data, "prompt")
        lines += ["External model usage is untracked by this local budget.",
                  "Save the model's JSON proposal, then import it for a local patch check.", _next(data, _CLI + " import-result --help")]
    elif status in ("proposal_saved", "invalid_result", "provider_error"):
        headings = {"proposal_saved": "Proposal saved locally.", "invalid_result": "The proposal could not pass the local patch check.", "provider_error": "The model request failed."}
        lines = [headings[status]]
        if data.get("summary"):
            lines.append("Summary: " + _text(data["summary"], 500))
        risks = data.get("risks", [])
        if isinstance(risks, list):
            lines += ["Risk: " + _text(risk, 250) for risk in risks[:3]]
            if len(risks) > 3:
                lines.append("Additional risks are saved in the report.")
        lines += _path(data, "report") + _path(data, "diff", "Proposed diff")
        checked = data.get("diff_check", {})
        check_status = checked.get("status")
        label = {"matches_snapshot": "old text matches the bounded snapshot", "no_patch": "no patch proposed", "invalid": "invalid"}.get(check_status, "not available")
        lines.append("Patch check: " + label + ".")
        message = data.get("error") or (checked.get("detail") if check_status == "invalid" else None)
        if message:
            lines.append("Detail: " + _text(message))
        lines += ["Tests, builds, and benchmarks have not run; nothing was applied or published."] + _usage(data.get("usage"))
        default = _CLI + " doctor" if status == "provider_error" else "Inspect the saved report and proposed diff before deciding whether to apply the change."
        lines.append(_next(data, default))
    elif status == "error":
        message = data.get("error") or data.get("message") or "The command could not complete."
        lines = ["Error: " + _text(message)]
        lowered = str(message).lower()
        missing_config = (("config" in lowered or ".toml" in lowered) and any(word in lowered for word in ("missing", "no such file", "not found"))) or bool(re.search(r"\bno (?:worker )?configuration\b", lowered))
        command = _CLI + (" budget" if "budget exceeded" in lowered else " init" if missing_config else " doctor")
        lines.append(_next(data, command))
    elif status == "pr_limit_checked":
        author = _text(data.get("author"), 39)
        repo = _text(data.get("repository"), 140)
        opened = _number(data.get("opened", 0))
        limit = _number(data.get("limit", 0))
        remaining = _number(data.get("remaining", 0))
        if "since" in data:
            since = _text(data["since"], 20)
            through = _text(data["through"], 20)
            lines = [f"{author} opened {opened} pull requests in {repo} from {since} through {through}.",
                     f"{remaining} remaining under the limit of {limit} for this window."]
        else:
            day = _text(data.get("utc_date"), 10)
            lines = [f"Pull requests opened by {author} in {repo} on {day} UTC: {opened}.",
                     f"{remaining} remaining under the daily limit of {limit}."]
    elif status == "repos_list":
        groups = data.get("groups", {})
        total = sum(len(repositories) for repositories in groups.values() if isinstance(repositories, list))
        lines = ["Saved repositories: " + _number(data.get("count", total)) + "."]
        shown = 0
        for name, repositories in groups.items():
            if not isinstance(repositories, list) or shown >= _LIST_LIMIT:
                continue
            lines.append("Group " + _text(name, 100) + f" ({len(repositories)}):")
            for repository in repositories[:_LIST_LIMIT - shown]:
                shown += 1
                lines.append(f"  {shown}. {_text(repository, 160)}")
        if total > shown:
            lines.append(f"{total - shown} more group entries; use --json for all entries.")
        if not total:
            lines.append("No repositories saved. Add a repository or import a list to start.")
        lines += _path(data, "registry", "Repository list")
        lines.append(_next(data, _CLI + (" upgrade-libs --help" if total else " repos add --help")))
    elif status == "repos_updated":
        group = _text(data.get("group", "default"), 100)
        lines = ["Repository group updated: " + group + "."]
        for key, label in (("added", "Added"), ("already_present", "Already present"), ("removed", "Removed"), ("missing", "Not present")):
            values = data.get(key)
            if isinstance(values, list) and values:
                names = ", ".join(_text(value, 100) for value in values[:5])
                suffix = f", ... ({len(values) - 5} more; use --json)" if len(values) > 5 else ""
                lines.append(f"{label} ({len(values)}): {names}{suffix}")
        repositories = data.get("repositories", [])
        lines.append(f"Repositories in this group: {len(repositories)}")
        lines += _repository_rows(repositories)
        lines += _path(data, "registry", "Repository list")
        lines.append(_next(data, _CLI + " repos list"))
    elif status in ("issues_scanned", "issues_prepared"):
        lines = ["GitHub issue inventory" + (" and task preparation" if status == "issues_prepared" else "") + ". Zero model calls."]
        lines.append(f"Issues read: {_number(data.get('issues_seen', 0))}; task(s) in this batch: {len(data.get('tasks', []))}.")
        if data.get("rate_limited"):
            lines.append("The scan stopped at GitHub's rate limit. Retry when the limit resets.")
        checks = data.get("assignment_checks", {})
        screening = data.get("link_screened")
        if data.get("deferred_issues"):
            if checks.get("continuations"):
                lines.append(f"Deferred by the cached assignment check limit: {_number(data['deferred_issues'])}.")
            elif screening:
                lines.append(f"Deferred by the link-check limit: {_number(data['deferred_issues'])}.")
            else:
                lines.append(f"Deferred by the preparation limit: {_number(data['deferred_issues'])}. Prepare another batch from the cache when ready.")
            resume_key = "link_screen_resume_command" if screening else "preparation_resume_command"
            if data.get(resume_key):
                lines.append("  Continue with " + _text(data[resume_key], 2000))
        if data.get("skip_assigned"):
            lines.append("Assignment filter enabled. Eligible issues have a known unassigned status.")
        if checks:
            lines.append(f"Cached assignment checks: {_number(checks['made'])} of {_number(checks['limit'])}.")
            if checks["continuations"]:
                lines.append("Commands for later issues are in the manifest or --json output.")
        for scan in data.get("repositories", []):
            lines.append(_text(scan.get("repository")) + f": {_number(scan.get('returned', 0))} issue(s); " +
                         ("page range exhausted." if scan.get("complete") else "coverage is partial or cached."))
            lines.append("  Coverage: " + _text(scan.get("coverage", ""), 1000))
            for hint in scan.get("publication_hints", []):
                lines.append("  " + _text(hint))
            if scan.get("publication_hint_error"):
                lines.append("  Could not check PR creation settings. " + _text(scan["publication_hint_error"]))
            if data.get("link_screened"):
                lines.append(f"  No confirmed open PR claim for {len(scan.get('issues', []))} issue(s).")
            for issue in scan.get("issues", [])[:5]:
                lines.append("  #" + _number(issue.get("number")) + " " + _text(issue.get("title"), 160) +
                             " | " + _assignee_status(issue.get("assignees")))
            if len(scan.get("issues", [])) > 5:
                lines.append("  Additional issue titles and URLs are in the manifest or --json output.")
            if scan.get("resume_command"):
                lines.append("  Resume: " + _text(scan["resume_command"], 2000))
        for item in data.get("tasks", [])[:_LIST_LIMIT]:
            lines.append(_text(item.get("repository")) + " #" + _number(item.get("issue")) +
                         (" | reused task " if item.get("reused") else " | task ") + _text(item.get("task_id")) +
                         " | " + _assignee_status(item.get("assignees")))
            if item.get("base_branch"):
                lines.append("  Base branch " + _text(item["base_branch"], 255))
            lines += _path(item, "task", "  Task file")
            if not item.get("comments_complete"):
                lines.append("  Discussion context is partial; read the remaining comments before a handoff.")
        if len(data.get("tasks", [])) > _LIST_LIMIT:
            lines.append("Additional task paths are in the manifest and --json output.")
        if data.get("skipped"):
            lines.append(f"Reused/skipped existing or out-of-scope work: {len(data['skipped'])}; details are in the manifest or --json output.")
            for item in data["skipped"][:_LIST_LIMIT]:
                if "requested_base_branch" in item:
                    lines.append("  " + _text(item["repository"]) + " #" + _number(item["issue"]) + " " + _text(item["reason"]))
            linked = [item for item in data["skipped"] if item.get("pull_request")]
            for item in linked[:_LIST_LIMIT]:
                lines.append("  Skipped " + _text(item["repository"]) + " #" + _number(item["issue"]) +
                             " because GitHub linked the open PR " + _text(item["pull_request"]) + ".")
        merged = data.get("merged_pull_requests", [])
        if merged:
            lines.append("Merged PRs claim work on " + _number(len(merged)) + " issue(s). Verify the current behavior before starting a patch.")
            for item in merged[:_LIST_LIMIT]:
                lines.append("  " + _text(item["repository"]) + " #" + _number(item["issue"]) + " | " +
                             _text(item["pull_request"]) + " merged into " + _text(item["base_branch"]) +
                             " on " + _text(item["merged_at"][:10]) + ".")
        title_coverage = data.get("pull_request_title_coverage")
        if title_coverage:
            lines.append(_text(title_coverage))
        references = data.get("pull_request_references", [])
        if references:
            lines.append("Pull request references for manual review (" + _number(len(references)) + ").")
            for item in references[:_LIST_LIMIT]:
                line = ("  " + _text(item["repository"]) + " #" + _number(item["issue"]) + " | " +
                        _text(item["pull_request"]) + " | " + _text(item["state"]).lower())
                if item["state"] == "MERGED":
                    line += " into " + _text(item["base_branch"]) + " on " + _text(item["merged_at"][:10])
                if item.get("source") == "comment":
                    line += " (issue comment)"
                elif item.get("source") == "commit":
                    line += " (commit mentioned by the issue)"
                elif item.get("source") == "title":
                    line += " (title mention)"
                elif item.get("source") == "cross_repository":
                    line += " (different repository)"
                lines.append(line + ".")
            if len(references) > _LIST_LIMIT:
                lines.append("Additional references are in the manifest or --json output.")
        for failure in data.get("failures", [])[:_LIST_LIMIT]:
            lines.append("Could not prepare/read " + _text(failure.get("repository")) +
                         (" #" + _number(failure["issue"]) if "issue" in failure else "") + ": " + _text(failure.get("error")))
        if data.get("dry_run"):
            lines.append("Preview only; catalog, task files, manifest and queue were not changed.")
        elif data.get("queued"):
            lines.append("Tasks are in the local worker queue; inference remains subject to its weekly budget.")
        lines += _path(data, "catalog", "Issue catalog") + _path(data, "manifest", "Scan manifest")
        lines.append("Enumeration is not model review. No patch was applied, project tests run or GitHub contribution published.")
        lines.append(_next(data, _CLI + " issues --help"))
    elif status in ("campaign_prepared", "upgrade_prepared"):
        lines = _campaign_lines(data)
    elif isinstance(data.get("repositories"), list):
        repos = data["repositories"]
        lines = [f"Found {len(repos)} repository candidate(s)."]
        if data.get("query"):
            lines.append("Query: " + _text(data["query"]))
        if data.get("starred_by"):
            lines.append("Starred by " + _text(data["starred_by"]) +
                         (" since " + _text(data["window_start"]) if data.get("window_start") else "") + ".")
        for index, repo in enumerate(repos[:_LIST_LIMIT], 1):
            if not isinstance(repo, dict):
                continue
            name = repo.get("repository") or repo.get("full_name") or repo.get("name")
            starred = " | starred " + _text(repo["starred_at"])[:10] if repo.get("starred_at") else ""
            lines.append(f"{index}. {_text(name)} | {_text(repo.get('language') or 'language unknown')} | {_number(repo.get('stars', 0))} stars{starred}")
            if repo.get("description"):
                lines.append("   " + _text(repo["description"], 80))
        if len(repos) > _LIST_LIMIT:
            lines.append(f"{len(repos) - _LIST_LIMIT} more candidates; use --json for all entries.")
        lines.append("Coverage: " + _text(data.get("coverage") or "Bounded search; this is not a complete GitHub inventory."))
        if data.get("incomplete_results"):
            lines.append("GitHub reported incomplete search results. Narrow the query to improve coverage.")
        if data.get("starred_by") and isinstance(data.get("next_cursor"), dict):
            cursor = data["next_cursor"]
            lines.append(f"Continue with --start-page {cursor['page']} --start-offset {cursor['offset']}.")
        if data.get("saved_group") is not None:
            lines.append("Saved " + _number(data.get("saved_count", 0)) + " repository candidate(s) to group " + _text(data["saved_group"], 100) + ".")
        lines += _path(data, "output", "Saved results")
        checkpoint = data.get("checkpoint")
        if data.get("remaining"):
            lines.append(_number(data["remaining"]) + " later star(s) remain. " +
                         ("Repeat the command to continue." if checkpoint else "Raise --limit to include them."))
        if isinstance(checkpoint, dict):
            lines.append("The next --new check starts after these stars." if checkpoint.get("saved") else
                         "Another check changed the checkpoint first; this run did not move it.")
    elif all(key in data for key in ("caps", "used", "reserved", "remaining")):
        lines = _budget(data)
    elif "checks" in data:
        lines = ["Setup diagnostics (no inference)"]
        checks = data["checks"]
        checks = [{"name": name, **value} if isinstance(value, dict) else {"name": name, "message": value} for name, value in checks.items()] if isinstance(checks, dict) else checks
        actions, failures = [], []
        for check in checks if isinstance(checks, list) else []:
            if isinstance(check, dict):
                label = _text(check.get('status', 'info')).replace('_', ' ')
                lines.append(f"[{label}] {_text(check.get('name') or check.get('check') or 'Check')}: {_text(check.get('message') or check.get('detail') or '')}")
                action = _action(check)
                if action:
                    lines.append("  Next: " + action)
                    actions.append(action)
                    if check.get("status") not in ("ok", "passed", "ready", "info"):
                        failures.append(action)
        ready = data.get("ready_for_inference", data.get("ready"))
        if ready is not None:
            lines.append("Ready for model calls: " + _text(ready) + ".")
        default = failures[0] if failures else actions[0] if actions else _CLI + (" prepare --help" if ready else " configure --help")
        lines.append(_next(data, default))
    elif status in ("queued", "task_queued"):
        lines = ["Task queued for local review."] + _path(data, "repository") + _path(data, "task")
        if data.get("task_id"):
            lines.append("Task: " + _text(data["task_id"], 24))
        lines.append(_next(data, _CLI + " queue"))
    elif status == "worker_preview":
        tasks = data.get("tasks", [])
        totals = data.get("totals", {})
        lines = [f"Worker preview: {len(tasks)} queued task(s).", "Zero model calls; nothing charged.",
                 f"Aggregate reservation: {_number(totals.get('tokens'))} tokens, {_money(totals.get('microusd'))}, {_number(totals.get('jobs'))} job(s).",
                 "Fits remaining budget: " + _text(data.get("would_fit_budget")) + "."]
        for item in tasks[:10]:
            if isinstance(item, dict):
                lines.append("  " + _task_name(item))
        lines += _counts(data)
        if tasks:
            lines.append(_next(data, _CLI + (" budget" if data.get("would_fit_budget") is False else " worker")))
        else:
            lines += ["No queued tasks to preview.", _next({}, _CLI + " prepare --help")]
    elif isinstance(data.get("tasks"), list):
        tasks = data["tasks"]
        lines = [("Tasks added to the local queue: " if status == "enqueued" else "Local tasks: ") + str(len(tasks))] if tasks else ["Local queue is empty."]
        for index, item in enumerate(data["tasks"][:30], 1):
            if isinstance(item, dict):
                suffix = " (already present)" if item.get("already_present") else ""
                lines.append(f"{index}. {_task_name(item)} | {_text(item.get('status', 'queued'))}{suffix}" + (" | " + _text(item["target"]) if item.get("target") else ""))
        if len(data["tasks"]) > 30:
            lines.append(f"{len(data['tasks']) - 30} more tasks; use --json for all entries.")
        if tasks:
            lines += _counts(data)
        lines.append(_next(data, _CLI + " doctor") if tasks else _next({}, _CLI + " prepare --help"))
    elif isinstance(status, str) and status.startswith("worker"):
        lines = ["Local worker summary"]
        for key in ("processed", "succeeded", "failed", "skipped", "remaining"):
            if key in data:
                lines.append(key.capitalize() + ": " + _number(data[key]))
        if data.get("stop_reason"):
            lines.append("Stopped: " + _text(str(data["stop_reason"]).replace("_", " ")))
        if data.get("calls_made") == 0 or data.get("dry_run"):
            lines.append("Zero model calls; no inference usage.")
        for item in data.get("results", [])[:10]:
            if isinstance(item, dict):
                lines.append(_task_name(item) + ": " + _text(item.get("status", "unknown")))
                if item.get("status") == "completed" and item.get("summary"):
                    lines.append("  Summary: " + _text(item["summary"], 250))
                lines += ["  " + line for line in _path(item, "report")]
                if item.get("error"):
                    lines.append("  Error: " + _text(item["error"]))
        lines += _counts(data)
        lines.append(_next(data, _CLI + " queue"))
    else:
        if status:
            lines.append(_text(str(status).replace("_", " ").capitalize()))
        lines += _fallback(data)
    return "\n".join(lines).strip() or "No displayable details."
