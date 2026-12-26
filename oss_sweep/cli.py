"""Local CLI: discover, prepare, budget and save proposals without executing them."""

import argparse
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import sysconfig
import tempfile
import tomllib
from types import SimpleNamespace
from uuid import uuid4

from .budget import BudgetLedger
from .config import DEFAULT_CONFIG, issue_exclusions, load_config, update_config
from .github import (
    DesignAgreementError, GitHubClient, GitHubError, GitHubIssueReadError, GitHubRateLimitError, PR_TITLE_SCAN_LIMIT,
    validate_base_branch,
)
from . import providers
from .proposals import check_diff, parse_proposal
from .tasks import KINDS, build_prompt, campaign_hints, prepare_task, publication_hints, task_id, validate_task
from .queue import TaskQueue
from .worker import run_worker, validate_options
from .diagnostics import diagnose
from .presentation import render
from .pr_feedback import read_pull_request_feedback
from .repositories import RepositoryStore
from .stars import StarCheckpoint
from .fleet import CachedSource, partition
from .supervisor import add_supervisor_parser, supervisor_command
from .alerts import AlertStore, monitor_pull_requests
from . import ci_triage
from .bundle import add_bundle_parser, bundle_command
from . import gate


MAX_INPUT_BYTES = 2 * 1024 * 1024
_MAX_INT = 2**63 - 1
_JSON_OUTPUT = ContextVar("oss_sweep_json_output", default=False)
_UPGRADE_COMMANDS = ("upgrade-libs", "upgrade-deps")
_MAX_EXPLICIT_ISSUES = 100
_NEW_STAR_DAYS = 7


def _emit(value, stream=None):
    output = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) if _JSON_OUTPUT.get() else render(value)
    print(output, file=stream or sys.stdout)


def _deliver(value, sink=None, stream=None):
    if sink is None:
        _emit(value, stream)
    else:
        sink.append(value)


def _atomic_write(path, text, overwrite=True):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".oss-sweep-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            os.replace(temporary, path)
        elif os.name == "nt":
            # Windows rename refuses existing destinations, including on exFAT.
            os.rename(temporary, path)
        else:
            # A hard link atomically creates a destination without overwriting it.
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


def _utc_since(value):
    """Write a --since date or UTC offset in GitHub's timestamp form; callers validate it."""
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return value + "T00:00:00Z"
    return value[:-6] + "Z" if value.endswith("+00:00") else value


def _write_json(path, value):
    return _atomic_write(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n")


def _read_text(path):
    with Path(path).open("rb") as handle:
        raw = handle.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Input exceeds the 2 MiB limit")
    return raw.decode("utf-8")


def _read_task(path, limits):
    try:
        task = json.loads(_read_text(path))
    except (ValueError, RecursionError) as error:
        raise ValueError("Task must be bounded UTF-8 JSON") from error
    return _check_task_limits(task, limits)


def _check_task_limits(task, limits):
    validate_task(task, limits["max_context_bytes"])
    if len(task["files"]) > limits["max_files"]:
        raise ValueError("Task exceeds the local file count limit")
    if any(len(file["content"].encode("utf-8")) > limits["max_file_bytes"] for file in task["files"]):
        raise ValueError("Task exceeds the local per-file byte limit")
    return task


def _decimal(value, name):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"{name} must be a nonnegative finite decimal")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{name} must be a nonnegative finite decimal") from None
    if not amount.is_finite() or amount < 0 or amount > _MAX_INT:
        raise ValueError(f"{name} must be a nonnegative finite decimal")
    return amount


def _rates(config):
    kind = config["provider"].get("kind")
    if kind not in ("manual", "ollama", "openai"):
        raise ValueError("Provider kind must be manual, ollama, or openai")
    if kind != "openai":
        return Decimal(0), Decimal(0)
    inputs = _decimal(config["rates"].get("input_per_million"), "rates.input_per_million")
    outputs = _decimal(config["rates"].get("output_per_million"), "rates.output_per_million")
    if inputs <= 0 or outputs <= 0:
        raise ValueError("OpenAI API mode requires positive input and output USD-per-million rates")
    return inputs, outputs


def _cost(inputs, outputs, rates):
    # USD / million tokens has the same numeric value as micro-USD / token.
    with localcontext() as context:
        context.prec = max(80, sum(len(rate.as_tuple().digits) for rate in rates) + 40)
        return int((Decimal(inputs) * rates[0] + Decimal(outputs) * rates[1]).to_integral_value(rounding=ROUND_CEILING))


def _ledger(config, state):
    budget = config["budget"]
    usd = _decimal(budget.get("weekly_usd"), "budget.weekly_usd")
    with localcontext() as context:
        context.prec = max(80, len(usd.as_tuple().digits) + 10)
        microusd = int((usd * 1000000).to_integral_value(rounding=ROUND_FLOOR))
    return BudgetLedger(state / "budget.sqlite3", budget.get("weekly_tokens"), microusd,
                        budget.get("weekly_jobs"))


def _usage(inputs, outputs, rates):
    return {"tracked": True, "input_tokens": inputs, "output_tokens": outputs,
            "total_tokens": inputs + outputs, "microusd": _cost(inputs, outputs, rates),
            "accounting": "reported_tokens", "cost_basis": "operator-configured rates, not a billing receipt"}


def _save_result(state, task, text, route, usage, error=None, result_sink=None):
    directory = state / "results" / task["id"] / route
    proposal = None
    if error is None:
        try:
            proposal = parse_proposal(text)
            checked = check_diff(task, proposal["unified_diff"])
        except ValueError as failure:
            checked = {"status": "invalid", "files": [], "detail": str(failure)}
    else:
        checked = {"status": "invalid", "files": [], "detail": error}
    status = "provider_error" if error else ("invalid_result" if checked["status"] == "invalid" else "proposal_saved")
    report = {"schema_version": 1, "status": status, "task_id": task["id"],
              "repository": task["repository"], "base_sha": task["base_sha"],
              "created_at": datetime.now(timezone.utc).isoformat(), "usage": usage,
              "proposal": proposal, "diff_check": checked,
              "tests": "not_run", "builds": "not_run", "benchmarks": "not_run",
              "commands_executed": False, "publication": "local_only"}
    if "base_branch" in task:
        report["base_branch"] = task["base_branch"]
    if "issue" in task:
        report["issue"] = {key: task["issue"][key] for key in ("number", "url", "title", "updated_at")}
    for key in ("provider", "model", "attempt", "reservation_id", "reserved_tokens", "reserved_microusd", "overrun"):
        report[key] = usage.get(key)
    if error:
        report["error"] = error
    safe_raw = text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    raw_path = _atomic_write(directory / "raw.txt", safe_raw)
    diff_path = _atomic_write(directory / "proposed.diff", proposal["unified_diff"] if proposal else "")
    report_path = _write_json(directory / "report.json", report)
    _deliver({"status": status, "task_id": task["id"], "report": str(report_path),
           "raw": str(raw_path), "diff": str(diff_path), "diff_check": checked,
           "summary": proposal["summary"][:4000] if proposal else None,
           "risks": [risk[:1000] for risk in proposal["risks"][:10]] if proposal else [],
           "usage": usage, "commands_executed": False, "publication": "local_only"},
          result_sink, sys.stderr if error else None)
    return 2 if error else (3 if checked["status"] == "invalid" else 0)


def _review(args, config, state, result_sink=None, queued_task=None, *, audit=None):
    task = _read_task(args.task, config["limits"]) if queued_task is None else _check_task_limits(queued_task, config["limits"])
    prompt = audit[1] if audit else build_prompt(task, config["limits"]["max_context_bytes"])
    system = gate.SYSTEM if audit else providers.SYSTEM_PROMPT
    rates = _rates(config)
    maximum_output = config["limits"]["max_output_tokens"]
    if audit:
        maximum_output = min(maximum_output, 1024)
    estimated_input = len((system + prompt).encode("utf-8")) + 2048
    reserved_tokens = estimated_input + maximum_output
    reserved_cost = _cost(estimated_input, maximum_output, rates)
    attempt = args.attempt
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", attempt):
        raise ValueError("Attempt must be 1–64 letters, numbers, dots, underscores or hyphens")
    settings = config["provider"]
    model = settings.get("model", "")
    if not isinstance(model, str):
        raise ValueError("Provider model must be a string")
    ledger = _ledger(config, state)
    if args.dry_run:
        summary = ledger.summary()
        fits = all(amount <= summary["remaining"][key] for key, amount in
                   (("tokens", reserved_tokens), ("microusd", reserved_cost), ("jobs", 1)))
        _deliver({"status": "dry_run", "task_id": task["id"],
               "provider": settings.get("kind"), "model": model, "attempt": attempt,
               "reservation_estimate": {"tokens": reserved_tokens, "input_tokens": estimated_input,
                                        "output_tokens": maximum_output, "microusd": reserved_cost, "jobs": 1},
               "would_fit_budget": fits, "budget": summary, "usage_tracked": False,
               "calls_made": 0, "commands_executed": False,
               "note": "Estimates are local scheduling limits; provider readiness and duplicate attempts are checked when running."}, result_sink)
        return 0
    if settings.get("kind") == "manual":
        raise ValueError("Manual mode is enabled. Export a task for your own agent, or configure a model and run: python -m oss_sweep doctor")
    providers.validate_config(settings)
    job_key = f"{task['id']}:{settings['kind']}:{model}:{attempt}"
    if audit:
        job_key = f"audit:{audit[0]['head']}:{audit[0]['patch_sha256']}:{job_key}"
    reservation = ledger.reserve(reserved_tokens, reserved_cost, job_key)
    route = f"{settings['kind']}-{attempt}-{hashlib.sha256(job_key.encode()).hexdigest()[:12]}"
    provenance = {"provider": settings["kind"], "model": model, "attempt": attempt,
                  "reservation_id": reservation, "reserved_tokens": reserved_tokens,
                  "reserved_microusd": reserved_cost}
    try:
        if audit:
            nonce = gate.Gate(state).begin_audit(audit[0], prompt)
        options = {"system_prompt": system} if audit else {}
        result = providers.complete(settings, prompt, maximum_output, **options)
    except providers.ProviderError as failure:
        if failure.input_tokens is not None and failure.output_tokens is not None:
            usage = _usage(failure.input_tokens, failure.output_tokens, rates)
            ledger.settle(reservation, usage["total_tokens"], usage["microusd"])
            usage["overrun"] = usage["total_tokens"] > reserved_tokens or usage["microusd"] > reserved_cost
        else:
            ledger.fail_closed(reservation)
            usage = {"tracked": True, "accounting": "full_reservation_charged_usage_unknown",
                     "total_tokens": reserved_tokens, "microusd": reserved_cost, "overrun": None}
        if failure.retry_after_seconds is not None:
            usage["retry_after_seconds"] = failure.retry_after_seconds
        usage.update(provenance)
        if audit:
            _emit(gate.save_audit(state, audit[0], "", usage, str(failure),
                                  payload=prompt, nonce=nonce), sys.stderr)
            return 2
        return _save_result(state, task, "", route, usage, str(failure), result_sink=result_sink)
    except (Exception, KeyboardInterrupt):
        ledger.fail_closed(reservation)
        raise
    usage = _usage(result.input_tokens, result.output_tokens, rates)
    ledger.settle(reservation, usage["total_tokens"], usage["microusd"])
    usage.update(provenance)
    usage["overrun"] = usage["total_tokens"] > reserved_tokens or usage["microusd"] > reserved_cost
    if audit:
        event = gate.save_audit(state, audit[0], result.text, usage, payload=prompt, nonce=nonce)
        _emit(event)
        return 0 if event.get("verdict") == "approve" else 3
    return _save_result(state, task, result.text, route, usage, result_sink=result_sink)


def _demo(state):
    source = "def average(values):\n    return sum(values) // len(values)\n"
    raw = source.encode("utf-8")
    file = {"path": "src/average.py", "content": source,
            "blob_sha": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()}
    task = {"schema_version": 1, "repository": "oss-sweep/demo", "repository_url": "https://github.com/oss-sweep/demo",
            "base_sha": "0" * 40, "kind": "bugfix", "target": "", "license": "MIT",
            "objective": "Return the fractional arithmetic mean: average([1, 2]) must be 1.5. Add a regression test.",
            "files": [file], "omitted": [], "tree_truncated": False, "validation_status": "not_run",
            "hints": campaign_hints([file], "bugfix", ""), "created_at": datetime.now(timezone.utc).isoformat()}
    task["id"] = task_id(task)
    proposal = {"summary": "Preserve the fractional mean and propose a regression test.",
                "unified_diff": "diff --git a/src/average.py b/src/average.py\n--- a/src/average.py\n+++ b/src/average.py\n@@ -1,2 +1,2 @@\n def average(values):\n-    return sum(values) // len(values)\n+    return sum(values) / len(values)\n"
                "diff --git a/tests/test_average.py b/tests/test_average.py\nnew file mode 100644\n--- /dev/null\n+++ b/tests/test_average.py\n@@ -0,0 +1,6 @@\n+import unittest\n+from src.average import average\n+\n+class AverageTests(unittest.TestCase):\n+    def test_fractional_mean(self):\n+        self.assertEqual(average([1, 2]), 1.5)\n",
                "validation_commands": ["python -m unittest discover -s tests -v"],
                "risks": ["Synthetic example only. No commands or tests have been run; empty-input behavior is unchanged."]}
    validate_task(task)
    if check_diff(task, proposal["unified_diff"])["status"] != "matches_snapshot":
        raise ValueError("Internal demo diff did not match its snapshot")
    task_path = _write_json(state / "demo-task.json", task)
    result_path = _write_json(state / "demo-result.json", proposal)
    saved = []
    _save_result(state, task, json.dumps(proposal), "demo-" + uuid4().hex[:12],
                 {"tracked": False, "provider": "demo", "accounting": "synthetic_fixture_no_inference"},
                 result_sink=saved)
    _emit({"status": "demo_ready", "task": str(task_path), "result": str(result_path),
           "report": saved[0]["report"], "diff": saved[0]["diff"], "diff_check": saved[0]["diff_check"],
           "calls_made": 0, "commands_executed": False, "synthetic": True,
           "next_command": "python -m oss_sweep doctor"})
    return 0


def _initial_config(args):
    text = DEFAULT_CONFIG
    kind = args.provider
    if kind != "manual" and not args.model:
        raise ValueError(f"Choose a model with: python -m oss_sweep init --provider {kind} --model MODEL_NAME")
    if args.model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}", args.model):
        raise ValueError("Use a model name without spaces, for example the name shown by ollama list")
    if kind == "manual" and args.model:
        raise ValueError("Choose --provider ollama or --provider openai when setting a model")
    text = text.replace('kind = "manual"', "kind = " + json.dumps(kind))
    text = text.replace('model = ""', "model = " + json.dumps(args.model or ""))
    if kind == "openai":
        text = text.replace('base_url = "http://127.0.0.1:11434"', 'base_url = "https://api.openai.com/v1"')
    for key, default in (("weekly_tokens", 100000), ("weekly_jobs", 10)):
        value = getattr(args, key)
        if value is not None:
            if not 0 <= value <= _MAX_INT:
                raise ValueError(f"--{key.replace('_', '-')} must be nonnegative")
            text = text.replace(f"{key} = {default}", f"{key} = {value}")
    for flag, key, default in (("weekly_usd", "weekly_usd", "5.00"),
                                ("input_rate", "input_per_million", "0"),
                                ("output_rate", "output_per_million", "0")):
        value = getattr(args, flag)
        if value is not None:
            amount = _decimal(value, flag)
            if flag == "weekly_usd" and amount * 1000000 > _MAX_INT:
                raise ValueError("Weekly USD allowance is too large")
            text = text.replace(f'{key} = "{default}"', f"{key} = " + json.dumps(str(amount)))
    return text


def _queue(state):
    return TaskQueue(state / "queue.sqlite3")


def _repo_store(args):
    path = args.repos_file or args.config.resolve().with_name("oss-sweep-repos.json")
    return RepositoryStore(path.resolve())


def _skill_command(args, managed_launcher=None):
    from .skill_install import install_skill
    checkout = Path(__file__).resolve().parent.parent
    project_root = checkout if (checkout / "pyproject.toml").is_file() and (checkout / "oss_sweep" / "__main__.py").is_file() else None
    source = args.source
    if source is None:
        candidates = [checkout / "skills" / "oss-sweep",
                      Path(sysconfig.get_path("data")) / "share" / "oss-sweep" / "skills" / "oss-sweep"]
        source = next((path for path in candidates if (path / "SKILL.md").is_file()), None)
    if source is None:
        raise ValueError("Skill files were not found. Use the source checkout or pass --source PATH to its skills/oss-sweep directory.")
    source = source.expanduser().resolve()
    homes = {"codex": Path.home() / ".agents" / "skills",
             "claude": Path.home() / ".claude" / "skills",
             "antigravity": Path.home() / ".gemini" / "config" / "skills"}
    destination = (args.path or homes[args.agent] / "oss-sweep").expanduser().resolve()
    if args.skill_action == "show":
        event = {"status": "skill_package", "source": str(source), "agent": args.agent,
                 "destination": str(destination), "installed": (destination / "SKILL.md").is_file(),
                 "invocation": "$oss-sweep" if args.agent == "codex" else "/oss-sweep"}
        if not event["installed"]:
            event["next_command"] = "python -m oss_sweep skill install" + (" --agent " + args.agent if args.agent != "codex" else "")
        _emit(event)
        return 0
    workspace = args.workspace.expanduser().resolve() if args.workspace else None
    result = install_skill(source, destination, project_root=project_root,
                           workspace=workspace or (Path.cwd() if managed_launcher else None),
                           managed_launcher=managed_launcher)
    _emit({**result, "status": "skill_installed", "agent": args.agent,
           "invocation": "$oss-sweep" if args.agent == "codex" else "/oss-sweep",
           "note": "The skill uses the host agent by default; provider workers remain an explicit alternative."})
    return 0


def _repos_command(args):
    store = _repo_store(args)
    if args.repos_action == "list":
        event = {"status": "repos_list", **store.list(args.group), "registry": str(store.path)}
    else:
        group = args.group or "default"
        if args.repos_action == "import":
            result = store.import_file(args.file, group)
        else:
            result = getattr(store, args.repos_action)(args.repositories, group)
        event = {"status": "repos_updated", "action": args.repos_action, **result,
                 "registry": str(store.path), "next_command": "python -m oss_sweep repos list"}
    _emit(event)
    return 0


def _selected_repositories(args):
    from .campaigns import select_repositories
    return select_repositories(args.repository, args.group, _repo_store(args), args.exclude, args.limit)


def _matches_package(item, selector):
    aliases = {"python": "python", "pypi": "python", "npm": "node", "node": "node", "unity": "unity"}
    if ":" in selector:
        prefix, selector = selector.split(":", 1)
        if aliases[prefix.lower()] != item["ecosystem"]:
            return False
    if item["ecosystem"] == "python":
        return re.sub(r"[-_.]+", "-", item["name"]).lower() == re.sub(r"[-_.]+", "-", selector).lower()
    return item["name"].lower() == selector.lower()


def _prepare_campaign(args, config, state, *, using_default_limits=False):
    repositories = _selected_repositories(args)
    if args.out and len(repositories) != 1:
        raise ValueError("--out names one task file. Omit it when preparing multiple repositories.")
    client = CachedSource(GitHubClient(), state / "source.sqlite3")
    events, failures = [], []
    for repository in repositories:
        try:
            task = prepare_task(client, repository, args.kind, args.objective, args.target, args.file, config["limits"],
                                base_branch=args.base_branch)
            path = _write_json(args.out or state / "tasks" / f"{task['id']}.json", task)
            event = {"status": "task_prepared", "task_id": task["id"], "task": str(path),
                     "repository": task["repository"], "base_sha": task["base_sha"],
                     "kind": task["kind"], "target": task["target"],
                     "files": [file["path"] for file in task["files"]], "hints": task["hints"],
                     "tree_truncated": task["tree_truncated"], "omitted_count": len(task["omitted"]),
                     "tests": "not_run", "commands_executed": False, "using_default_limits": using_default_limits}
            if "base_branch" in task:
                event["base_branch"] = task["base_branch"]
            if args.enqueue:
                event["queue"] = _queue(state).enqueue(task)
                event["next_command"] = "python -m oss_sweep worker --dry-run"
            events.append(event)
        except (ValueError, OSError, GitHubError) as error:
            if len(repositories) == 1:
                raise
            failures.append({"repository": repository, "error": str(error)})
    if len(repositories) == 1:
        _emit(events[0])
    else:
        _emit({"status": "campaign_prepared", "tasks": events, "failures": failures,
               "queued": args.enqueue, "dry_run": False, "using_default_limits": using_default_limits,
               "calls_made": 0, "next_command": "python -m oss_sweep worker --dry-run" if args.enqueue else "python -m oss_sweep export-task --help"})
    return 2 if failures else 0


def _command_text(arguments):
    if os.name == "nt":
        return "python -m oss_sweep " + " ".join("'" + str(value).replace("'", "''") + "'" for value in arguments)
    import shlex
    return "python -m oss_sweep " + shlex.join(map(str, arguments))


def _reported_assignees(record, *, cached):
    assignees = record.get("assignees")
    if not isinstance(assignees, dict):
        return None
    logins, total = assignees.get("logins"), assignees.get("total")
    if not isinstance(logins, list) or type(total) is not int or total < len(logins):
        return None
    return {"logins": logins, "total": total, "source": "cache" if cached else "github"}


def _branch_conflict(repository, number, saved, requested):
    return {"repository": repository, "issue": number, "base_branch": saved,
            "requested_base_branch": requested,
            "reason": "Saved task targets a different base branch; use --refresh to prepare it again"}


def _issue_campaign(args, config, state, *, using_default_limits=False):
    from .issues import IssueCatalog, IssueSource, check_issue_scope, prepare_issue_task
    excluded_issues = issue_exclusions(config)
    if not 1 <= args.limit <= 10000 or not 1 <= args.max_tasks <= 1000 or not 0 <= args.comments <= 5:
        raise ValueError("Use --limit 1–10000, --max-tasks 1–1000 and --comments 0–5")
    if not 1 <= args.max_pages <= 100 or not 1 <= args.start_page <= 1000000 or not 0 <= args.start_offset < 100:
        raise ValueError("Use --max-pages 1–100, --start-page 1–1000000 and --start-offset 0–99")
    if args.resume and (args.from_cache or args.issue or args.start_page != 1 or args.start_offset):
        raise ValueError("--resume uses a saved cursor; do not combine it with --from-cache, --issue or manual cursors")
    if args.issue and (args.all or args.start_page != 1 or args.start_offset):
        raise ValueError("--issue selects issue numbers directly; do not combine it with --all or manual cursors")
    if any(number < 1 for number in args.issue) or len(args.issue) > _MAX_EXPLICIT_ISSUES:
        raise ValueError(f"Select at most {_MAX_EXPLICIT_ISSUES} positive --issue numbers")
    if args.refresh and not (args.prepare or args.enqueue):
        raise ValueError("Use --refresh with --prepare or --enqueue")
    prepare_tasks = args.prepare or args.enqueue
    screen_assignments = args.skip_assigned and not prepare_tasks
    if args.base_branch is not None:
        if not prepare_tasks:
            raise ValueError("Use --base-branch with --prepare or --enqueue")
        validate_base_branch(args.base_branch)
    branch_args = ["--base-branch", args.base_branch] if args.base_branch is not None else []
    if args.include_pr_title_references and not args.skip_linked_prs:
        raise ValueError("Use --include-pr-title-references with --skip-linked-prs")
    screen_links = args.skip_linked_prs and not prepare_tasks
    screen_only = screen_assignments or screen_links
    if args.after_issue and not (args.from_cache and (prepare_tasks or screen_only)):
        raise ValueError(
            "Use --after-issue with --from-cache and --prepare, --enqueue, --skip-assigned or --skip-linked-prs"
        )
    labels = list(dict.fromkeys(label.strip() for value in args.label for label in value.split(",")))
    if len(labels) > 30 or any(not label or len(label) > 100 or any(ord(char) < 32 for char in label) for label in labels):
        raise ValueError("Use at most 30 nonempty label names of up to 100 characters")
    label_keys = {label.casefold() for label in labels}

    def matches_issue(record):
        return ((args.state == "all" or record["state"] == args.state)
                and label_keys.issubset({label.casefold() for label in record["labels"]}))

    selection = SimpleNamespace(**vars(args))
    selection.limit = args.repo_limit
    repositories = _selected_repositories(selection)
    after_repo, after_number = None, 0
    if args.after_issue:
        marker, separator, number = args.after_issue.rpartition("#")
        if not separator or not re.fullmatch(r"[1-9][0-9]{0,18}", number):
            raise ValueError("--after-issue must be a selected owner/name followed by # and an issue number")
        after_repo = next((repo for repo in repositories if repo.casefold() == marker.casefold()), None)
        if after_repo is None:
            raise ValueError("--after-issue must name a selected repository")
        after_number = int(number)
        repositories = repositories[repositories.index(after_repo):]
    catalog_path = state / "issues.sqlite3"
    if args.from_cache and not catalog_path.is_file():
        raise ValueError("No cached issues. Run: python -m oss_sweep issues REPO --all")
    catalog = (IssueCatalog(catalog_path, read_only=args.dry_run) if catalog_path.is_file() or not args.dry_run else None)
    client = GitHubClient()
    if not args.dry_run:
        client = CachedSource(client, state / "source.sqlite3")
    scans, events, skipped, failures, merged_prs = [], [], [], [], []
    pr_references = []

    def skip_excluded_issue(repository, number):
        if (repository.casefold(), number) not in excluded_issues:
            return False
        skipped.append({"repository": repository, "issue": number,
                        "reason": "Issue excluded by issues.exclude in local configuration"})
        return True

    slots, deferred = args.max_tasks, 0
    last_link_check = None
    link_deferred = False
    rate_limited = False
    order_args = ["--newest-first"] if args.newest_first else []
    issue_fields = ("number", "url", "title", "state", "labels", "updated_at")
    check_assignments = args.skip_assigned and args.from_cache
    assignment_limit = min(args.max_tasks * 5, 1000) if check_assignments else 0
    assignment_checks, assignment_deferred = 0, {}
    work_args = ["--enqueue" if args.enqueue else "--prepare"] if prepare_tasks else []
    work_args += [*branch_args, "--max-tasks", str(args.max_tasks), "--comments", str(args.comments)]
    if args.skip_assigned:
        work_args.append("--skip-assigned")
    if args.skip_linked_prs:
        work_args.append("--skip-linked-prs")
    if args.include_pr_title_references:
        work_args.append("--include-pr-title-references")
    if args.refresh:
        work_args += ["--refresh"]
    for path in args.file:
        work_args += ["--file", path]
    for repository in repositories:
        current_issue = None
        open_pr_titles = None
        try:
            scope = IssueCatalog.scope(repository, args.state, labels, newest_first=args.newest_first)
            checkpoint = catalog.checkpoint(scope) if catalog else None
            start_page, start_offset = args.start_page, args.start_offset
            if args.resume:
                if checkpoint is None:
                    raise ValueError("No saved scan for this repository, state, labels and order. Start a scan without --resume")
                if checkpoint.get("complete"):
                    next_step = "screen cached issues" if screen_only else "prepare tasks"
                    skipped.append({"repository": repository,
                                    "reason": f"The saved scan is complete. Use --from-cache to {next_step} or start a new scan"})
                    continue
                start_page, start_offset = checkpoint["next_page"], checkpoint["next_offset"]
            def save_page(records, cursor):
                if catalog and not args.dry_run:
                    catalog.save_page(repository, records, scope, cursor)
            if args.from_cache:
                records = list(catalog.records(
                    repository, args.state, labels, args.issue, newest_first=args.newest_first
                ))
                if repository == after_repo:
                    if args.newest_first:
                        records = [record for record in records if record["number"] < after_number]
                    else:
                        records = [record for record in records if record["number"] > after_number]
                scan = {"repository": repository, "returned": len(records), "from_cache": True,
                        "complete": False, "coverage": "Cached records only; current GitHub state and full coverage are not verified."}
            elif args.issue:
                records = []
                for number in dict.fromkeys(args.issue):
                    if skip_excluded_issue(repository, number):
                        continue
                    current_issue = number
                    try:
                        records.append(client.issue(repository, number))
                    except GitHubIssueReadError as error:
                        failures.append({"repository": repository, "issue": number, "error": str(error)})
                records = [record for record in records if matches_issue(record)]
                if args.newest_first:
                    records.sort(key=lambda record: record["number"], reverse=True)
                if catalog and not args.dry_run:
                    catalog.save_page(repository, records)
                scan = {"repository": repository, "returned": len(records), "complete": False,
                        "coverage": "Only the explicitly selected issue numbers; not a backlog scan."}
            else:
                found = client.issues(repository, state=args.state, labels=labels, limit=None if args.all else args.limit,
                                      start_page=start_page, start_offset=start_offset, max_pages=args.max_pages,
                                      on_page=save_page, newest_first=args.newest_first)
                records = found["issues"]
                scan = {key: value for key, value in found.items() if key != "issues"}
                scan["repository"] = repository
                if found.get("error"):
                    failures.append({"repository": repository, "error": found["error"]})
                if not found["complete"] and not args.dry_run:
                    resume_args = ["--config", str(args.config.resolve()), "--state-dir", str(state), "issues", repository,
                                   "--state", args.state, "--all", "--resume", "--max-pages", str(args.max_pages), *order_args]
                    for label in labels:
                        resume_args += ["--label", label]
                    if args.skip_assigned or args.skip_linked_prs or branch_args:
                        resume_args += work_args
                    scan["resume_command"] = _command_text(resume_args)
            records = [record for record in records if not skip_excluded_issue(repository, record["number"])]
            scan["issues"] = [] if screen_only else [
                {**{key: record[key] for key in issue_fields},
                 "assignees": _reported_assignees(record, cached=args.from_cache)}
                for record in records
            ]
            scans.append(scan)
            if scan.get("rate_limited"):
                rate_limited = True
                break
            if args.skip_linked_prs and records:
                try:
                    hints = publication_hints(client._active_public_repo(repository))
                except GitHubRateLimitError:
                    raise
                except GitHubError as error:
                    scan["publication_hint_error"] = str(error)
                else:
                    if hints:
                        scan["publication_hints"] = hints
            if not (prepare_tasks or screen_only):
                continue
            source = IssueSource(client, repository, base_branch=args.base_branch) if prepare_tasks else None
            if args.skip_linked_prs:
                records.sort(key=lambda issue: issue["number"], reverse=args.newest_first)
            for record in records:
                number = record["number"]
                current_issue = number
                previous = catalog.prepared(repository, number) if prepare_tasks and catalog else None
                previous_failure = (catalog.failure(repository, number, base_branch=args.base_branch)
                                    if prepare_tasks and catalog and previous is None and not args.refresh else None)
                if previous_failure:
                    skipped.append({"repository": repository, "issue": number,
                                    "reason": "Preparation failed earlier; use --refresh --issue " + str(number) + " to retry",
                                    "previous_error": previous_failure})
                    continue
                if previous and not args.refresh and previous.get("base_branch") != args.base_branch:
                    skipped.append(_branch_conflict(repository, number, previous.get("base_branch"), args.base_branch))
                    continue
                if previous and not args.refresh and (not args.enqueue or previous["enqueued"]):
                    skipped.append({"repository": repository, "issue": number, "task_id": previous["task_id"],
                                    "task": str(state / "tasks" / f"{previous['task_id']}.json"),
                                    "reason": "Issue already has prepared work; use --refresh to regenerate its context"})
                    continue
                if (prepare_tasks or screen_links) and slots == 0:
                    deferred += 1
                    link_deferred |= args.skip_linked_prs
                    continue
                if check_assignments and assignment_checks == assignment_limit:
                    assignment_deferred.setdefault(repository, []).append(number)
                    deferred += 1
                    continue
                if not args.skip_assigned:
                    slots -= 1
                checking_assignment = check_assignments
                try:
                    reused = previous is not None and not args.refresh
                    cached = args.from_cache
                    if args.skip_linked_prs and not args.skip_assigned:
                        last_link_check = f"{repository}#{number}"
                    if cached and (args.skip_assigned or not reused):
                        if check_assignments:
                            assignment_checks += 1
                        record = client.issue(repository, number)
                        cached = False
                        if catalog and not args.dry_run:
                            catalog.save_page(repository, [record])
                        if not matches_issue(record):
                            skipped.append({"repository": repository, "issue": number,
                                            "reason": "Current issue no longer matches the requested state/labels"})
                            continue
                    assignees = _reported_assignees(record, cached=cached)
                    if args.skip_assigned:
                        if assignees is None or assignees["total"] > 0:
                            skipped.append({"repository": repository, "issue": number, "assignees": assignees,
                                            "reason": "Issue assignment is unknown" if assignees is None else "Issue is assigned"})
                            continue
                        if prepare_tasks or screen_links:
                            slots -= 1
                    checking_assignment = False
                    if args.skip_linked_prs:
                        if args.skip_assigned:
                            last_link_check = f"{repository}#{number}"
                        try:
                            linked_pr, merged_pr, references = client.issue_pull_request_links(repository, number)
                        except GitHubRateLimitError:
                            raise
                        except (GitHubError, ValueError) as error:
                            failures.append({"repository": repository, "issue": number, "error": str(error)})
                            continue
                        if linked_pr:
                            skipped.append({"repository": repository, "issue": number, "assignees": assignees,
                                            "reason": "An open pull request links to work on this issue",
                                            "pull_request": linked_pr})
                            continue
                        if merged_pr:
                            merged_prs.append({"repository": repository, "issue": number,
                                               "pull_request": merged_pr["url"], "base_branch": merged_pr["base_branch"],
                                               "merged_at": merged_pr["merged_at"]})
                        if args.include_pr_title_references:
                            if open_pr_titles is None:
                                try:
                                    open_pr_titles = client.open_pull_request_title_references(repository)
                                except GitHubRateLimitError:
                                    raise
                                except GitHubError as error:
                                    open_pr_titles = {}
                                    failures.append({"repository": repository,
                                                     "error": f"Could not check open pull request titles: {error}"})
                            known_references = {reference["url"].casefold() for reference in references}
                            title_references = [reference for reference in open_pr_titles.get(number, [])
                                                if reference["url"].casefold() not in known_references]
                            references = [*references, *title_references]
                        for reference in references:
                            details = {key: reference[key] for key in ("state", "base_branch", "merged_at", "source")
                                       if key in reference}
                            pr_references.append({"repository": repository, "issue": number,
                                                  "pull_request": reference["url"], **details})
                    if screen_only:
                        scan["issues"].append({**{key: record[key] for key in issue_fields},
                                               "assignees": assignees})
                        continue
                    if reused:
                        task = _read_task(state / "tasks" / f"{previous['task_id']}.json", config["limits"])
                    else:
                        task = prepare_issue_task(source, record, config["limits"], requested_files=args.file,
                                                  comments_limit=args.comments)
                    check_issue_scope(task, repository, number, base_branch=args.base_branch)
                    event = {"repository": repository, "issue": number, "issue_url": record["url"],
                             "assignees": assignees,
                             "task_id": task["id"], "base_sha": task["base_sha"], "reused": reused,
                             "files": [file["path"] for file in task["files"]], "tests": "not_run",
                             "comments_complete": task["issue"]["comments_complete"],
                             "body_truncated": task["issue"]["body_truncated"]}
                    if "base_branch" in task:
                        event["base_branch"] = task["base_branch"]
                    if not args.dry_run:
                        path = _write_json(state / "tasks" / f"{task['id']}.json", task)
                        mapping = catalog.register(repository, number, task["id"], refresh=args.refresh,
                                                   base_branch=args.base_branch)
                        if mapping.get("base_branch") != args.base_branch:
                            skipped.append(_branch_conflict(repository, number, mapping.get("base_branch"), args.base_branch))
                            continue
                        if mapping["task_id"] != task["id"]:
                            task = _read_task(state / "tasks" / f"{mapping['task_id']}.json", config["limits"])
                            check_issue_scope(task, repository, number, base_branch=args.base_branch)
                            event.update(task_id=task["id"], base_sha=task["base_sha"], reused=True,
                                         files=[file["path"] for file in task["files"]],
                                         comments_complete=task["issue"]["comments_complete"], body_truncated=task["issue"]["body_truncated"])
                            path = state / "tasks" / f"{task['id']}.json"
                        event["task"] = str(path)
                        if args.enqueue:
                            event["queue"] = _queue(state).enqueue(task)
                            catalog.mark_enqueued(repository, number, task["id"])
                    events.append(event)
                except GitHubRateLimitError:
                    raise
                except (ValueError, OSError, GitHubError, sqlite3.Error) as error:
                    failures.append({"repository": repository, "issue": number, "error": str(error)})
                    if prepare_tasks and catalog and not args.dry_run and not checking_assignment:
                        catalog.record_failure(repository, number, error, base_branch=args.base_branch)
        except GitHubRateLimitError as error:
            failure = {"repository": repository, "error": str(error)}
            if current_issue is not None:
                failure["issue"] = current_issue
            failures.append(failure)
            rate_limited = True
            break
        except (ValueError, OSError, GitHubError, sqlite3.Error) as error:
            failures.append({"repository": repository, "error": str(error)})
    command_prefix = ["--config", str(args.config.resolve()), "--state-dir", str(state)]
    next_arguments = command_prefix + (["worker", "--dry-run"] if args.enqueue else
        ["export-task", events[0]["task"]] if events and not args.dry_run else
        ["issues", *repositories, "--state", args.state, "--from-cache", *order_args])
    if not args.enqueue and not (events and not args.dry_run):
        if screen_only:
            next_arguments += ["--repo-limit", str(args.repo_limit)]
        elif not prepare_tasks:
            next_arguments.append("--prepare")
        next_arguments += work_args
        for label in labels:
            next_arguments += ["--label", label]
        for number in args.issue:
            next_arguments += ["--issue", str(number)]
    if args.dry_run or rate_limited:
        next_arguments = command_prefix + ["issues", *repositories, "--repo-limit", str(args.repo_limit), "--state", args.state,
                                           "--max-tasks", str(args.max_tasks), "--comments", str(args.comments), *order_args, *branch_args]
        for name in ("all", "prepare", "enqueue", "from_cache", "resume", "refresh", "skip_assigned",
                     "skip_linked_prs", "include_pr_title_references"):
            if getattr(args, name):
                next_arguments += ["--" + name.replace("_", "-")]
        if not args.all:
            next_arguments += ["--limit", str(args.limit)]
        next_arguments += ["--max-pages", str(args.max_pages), "--start-page", str(args.start_page), "--start-offset", str(args.start_offset)]
        for label in labels:
            next_arguments += ["--label", label]
        for number in args.issue:
            next_arguments += ["--issue", str(number)]
        for path in args.file:
            next_arguments += ["--file", path]
        if args.out:
            next_arguments += ["--out", str(args.out.resolve())]
        if args.after_issue:
            next_arguments += ["--after-issue", args.after_issue]
    continuations = []
    for repository, numbers in assignment_deferred.items():
        arguments = command_prefix + ["issues", repository, "--from-cache", "--state", args.state,
                                      *order_args, *work_args]
        for label in labels:
            arguments += ["--label", label]
        for offset in range(0, len(numbers), _MAX_EXPLICIT_ISSUES):
            batch = numbers[offset:offset + _MAX_EXPLICIT_ISSUES]
            follow_up = arguments + [value for number in batch for value in ("--issue", str(number))]
            continuations.append({"repository": repository, "issues": batch, "command": _command_text(follow_up)})
            if len(continuations) == 1 and not events and not rate_limited:
                next_arguments = follow_up
    preparation_resume = None
    if link_deferred and last_link_check and not (args.dry_run or rate_limited):
        resume_args = command_prefix + ["issues", *repositories, "--repo-limit", str(args.repo_limit),
                                        "--state", args.state, "--from-cache", "--after-issue", last_link_check,
                                        *order_args, *work_args]
        for flag, values in (("--label", labels), ("--issue", args.issue)):
            for value in values:
                resume_args += [flag, str(value)]
        preparation_resume = _command_text(resume_args)
        if not events:
            next_arguments = resume_args
    result = {"status": "issues_prepared" if prepare_tasks else "issues_scanned",
              "repositories": scans, "tasks": events, "skipped": skipped, "failures": failures,
              "merged_pull_requests": merged_prs,
              "deferred_issues": deferred,
              "issues_seen": sum(scan["returned"] for scan in scans), "dry_run": args.dry_run,
              "queued": args.enqueue and not args.dry_run, "calls_made": 0, "using_default_limits": using_default_limits,
              "next_command": _command_text(next_arguments)}
    if args.skip_linked_prs:
        result["pull_request_references"] = pr_references
    if args.include_pr_title_references:
        result["pull_request_title_coverage"] = (
            f"Title advisory checks up to {PR_TITLE_SCAN_LIMIT} of the most recently updated open pull requests "
            "per repository with an issue eligible for review."
        )
    if args.skip_assigned:
        result["skip_assigned"] = True
    if check_assignments:
        result["assignment_checks"] = {"made": assignment_checks, "limit": assignment_limit,
                                       "continuations": continuations}
    if screen_links:
        result["link_screened"] = True
    if rate_limited:
        result["rate_limited"] = True
    if preparation_resume:
        resume_key = "link_screen_resume_command" if screen_links else "preparation_resume_command"
        result[resume_key] = preparation_resume
    if not args.dry_run:
        result["catalog"] = str(catalog_path)
        result["manifest"] = str((args.out or state / "issues" / f"{uuid4().hex[:12]}.json").resolve())
        _write_json(result["manifest"], result)
    _emit(result)
    return 2 if failures else 0


def _upgrade_campaign(args, config, state, *, using_default_limits=False):
    from .campaigns import add_release_evidence
    from .dependencies import dependency_inventory, prepare_dependency_task, PyPIClient, NpmClient
    if not 0 <= args.max_lookups <= 100:
        raise ValueError("--max-lookups must be between 0 and 100")
    if args.python and not re.fullmatch(r"3\.[0-9]{1,2}", args.python):
        raise ValueError("--python needs a Python 3 minor version, for example 3.15")
    packages = []
    for value in args.package:
        for name in value.split(","):
            name = name.strip()
            if not re.fullmatch(r"(?:(?:python|pypi|node|npm|unity):)?(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", name, re.IGNORECASE):
                raise ValueError("Use package names with --package, for example --package numpy --package requests")
            if name not in packages:
                packages.append(name)
    if len(packages) > 20:
        raise ValueError("Filter at most 20 package names at a time")
    repositories = _selected_repositories(args)
    if args.out and len(repositories) != 1:
        raise ValueError("--out names one task file; omit it for a repository group")
    objective = args.objective.strip()
    objective += (" Major-version changes are allowed, with breaking changes and migration steps explained."
                  if args.allow_major else " Prefer updates within existing major versions; report major-version migrations separately for human review.")
    objective += (" Retain the project's existing minimum Python version unless a required change is explicitly justified."
                  " Use only verified release candidates in task hints for new version numbers. If candidates are absent or incompatible, explain missing evidence and return an empty diff rather than guessing.")
    client, pypi, npm = GitHubClient(), PyPIClient(), NpmClient()
    if not args.dry_run:
        client = CachedSource(client, state / "source.sqlite3")
    lookup_state = {"requests": 0, "cache": {}}
    def lookup(ecosystem, name):
        return (pypi if ecosystem in ("python", "pypi") else npm).latest(name)
    events, failures, skipped = [], [], []
    for repository in repositories:
        try:
            if not _JSON_OUTPUT.get():
                _emit({"status": "reading_dependencies", "repository": repository,
                       "note": "Reading pinned manifests and bounded registry metadata; no model calls."}, sys.stderr)
            task = prepare_dependency_task(client, repository, config["limits"], packages=packages,
                                           target_python=args.python, objective=objective.strip(), base_branch=args.base_branch)
            inventory = dependency_inventory(task["files"])
            if packages:
                inventory["dependencies"] = [item for item in inventory["dependencies"]
                    if any(_matches_package(item, name) for name in packages)]
            if not inventory["dependencies"]:
                skipped.append({"repository": repository,
                                "reason": "No matching supported dependency declarations in the bounded source snapshot; dynamic or omitted manifests may need manual inspection."})
                continue
            task, stats = add_release_evidence(task, inventory, lookup, offline=args.offline,
                                               max_lookups=args.max_lookups, state=lookup_state)
            validate_task(task, config["limits"]["max_context_bytes"])
            event = {"task_id": task["id"], "repository": task["repository"], "kind": task["kind"],
                     "target": task["target"], "files": [file["path"] for file in task["files"]],
                     "hints": task["hints"], **stats}
            if "base_branch" in task:
                event.update(base_branch=task["base_branch"], base_sha=task["base_sha"])
            if not args.dry_run:
                event["task"] = str(_write_json(args.out or state / "tasks" / f"{task['id']}.json", task))
                if args.enqueue:
                    event["queue"] = _queue(state).enqueue(task)
            events.append(event)
        except (ValueError, OSError, GitHubError, RuntimeError) as error:
            failures.append({"repository": repository, "error": str(error)})
    _emit({"status": "upgrade_prepared", "tasks": events, "failures": failures, "skipped": skipped,
           "queued": args.enqueue and not args.dry_run, "dry_run": args.dry_run,
           "using_default_limits": using_default_limits, "calls_made": 0,
           "registry_requests": lookup_state["requests"], "offline": args.offline,
           "next_command": ("python -m oss_sweep upgrade-libs --help" if args.dry_run or not events else
                            "python -m oss_sweep worker --dry-run" if args.enqueue else "python -m oss_sweep export-task --help")})
    return 2 if failures else 0


def _configure(args, config_path, config):
    changes = {}
    def change(section, key, value):
        changes.setdefault(section, {})[key] = value
    current = config["provider"]
    kind = args.provider or current.get("kind", "manual")
    changing_provider = kind != current.get("kind")
    model = args.model if args.model is not None else current.get("model", "")
    if kind == "manual":
        model = ""
        if args.model:
            raise ValueError("Choose --provider ollama or --provider openai when setting a model")
    elif not model or (changing_provider and args.model is None):
        raise ValueError(f"Choose a model: python -m oss_sweep configure --provider {kind} --model MODEL_NAME")
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}", model):
        raise ValueError("Use a model name without spaces")
    if args.provider is not None:
        change("provider", "kind", kind)
        if changing_provider:
            change("provider", "base_url", "https://api.openai.com/v1" if kind == "openai" else "http://127.0.0.1:11434")
    if args.model is not None or changing_provider:
        change("provider", "model", model)
    if kind == "openai" and (changing_provider or model != current.get("model")):
        # A different API model needs current prices; do not reuse another model's rates.
        change("rates", "input_per_million", "0")
        change("rates", "output_per_million", "0")
    for name in ("weekly_tokens", "weekly_jobs"):
        value = getattr(args, name)
        if value is not None:
            if not 0 <= value <= _MAX_INT:
                raise ValueError(f"--{name.replace('_', '-')} must be nonnegative")
            change("budget", name, value)
    for flag, section, name in (("weekly_usd", "budget", "weekly_usd"),
                                 ("input_rate", "rates", "input_per_million"),
                                 ("output_rate", "rates", "output_per_million")):
        value = getattr(args, flag)
        if value is not None:
            amount = _decimal(value, flag)
            if flag == "weekly_usd" and amount * 1000000 > _MAX_INT:
                raise ValueError("Weekly USD allowance is too large")
            change(section, name, str(amount))
    if not changes:
        raise ValueError("Choose what to change, for example: python -m oss_sweep configure --weekly-tokens 50000")
    update_config(config_path, changes)
    _emit({"status": "configured", "config": str(config_path), "provider": kind,
           "changed_fields": [section + "." + key for section, values in changes.items() for key in values],
           "next_command": "python -m oss_sweep doctor"})
    return 0


def _enqueue(paths, config, state):
    selected = []
    for path in paths:
        if path.is_dir():
            for file in path.glob("*.json"):
                selected.append(file)
                if len(selected) > 100:
                    raise ValueError("Add at most 100 task files at a time")
        else:
            selected.append(path)
    if not selected:
        raise ValueError("No JSON task files found in that directory. Prepare a task first.")
    if len(selected) > 100:
        raise ValueError("Add at most 100 task files at a time")
    # Validate every file before modifying the queue, so a typo cannot add half a batch.
    tasks = [_read_task(path, config["limits"]) for path in sorted(set(selected))]
    queue = _queue(state)
    _emit({"status": "enqueued", "tasks": [queue.enqueue(task) for task in tasks],
           "counts": queue.counts(), "next_command": "python -m oss_sweep worker --dry-run"})
    return 0


def _queue_command(args, state):
    queue = _queue(state)
    if args.action == "list":
        _emit({"status": "queue_list", "tasks": queue.list(args.limit, status=args.status), "counts": queue.counts(),
               "next_command": "python -m oss_sweep worker --dry-run"})
        return 0
    if not args.task_id:
        raise ValueError(f"Choose a task: python -m oss_sweep queue {args.action} TASK_ID")
    if args.action == "show":
        item = queue.get(args.task_id)
        task = item.pop("task")
        item.update(repository=task["repository"], objective=task["objective"],
                    files=[file["path"] for file in task["files"]])
        if args.out:
            item["task_file"] = str(_write_json(args.out, task))
        _emit({"status": "queue_task", "task": item})
    else:
        action = {"retry": queue.requeue, "cancel": queue.cancel, "recover": queue.recover}[args.action]
        item = action(args.task_id)
        _emit({"status": "queue_updated", "task": item, "counts": queue.counts()})
    return 0


def _worker_command(args, config, state):
    queue = _queue(state)
    settings = dict(max_jobs=args.max_jobs, watch=args.watch, poll_seconds=args.poll_seconds,
                    max_seconds=args.max_seconds)
    # Validate command limits before any diagnostics or task dispatch.
    validate_options(**settings)
    if args.dry_run:
        entries = queue.list(args.max_jobs, status="queued")
        previews = []
        totals = {"tokens": 0, "microusd": 0, "jobs": 0}
        for entry in entries:
            captured = []
            review_args = SimpleNamespace(task=None, dry_run=True, attempt="first")
            _review(review_args, config, state, captured, queue.get(entry["id"])["task"])
            estimate = captured[0]["reservation_estimate"]
            previews.append({"id": entry["id"], "repository": entry["repository"], "reservation_estimate": estimate})
            for key in totals:
                totals[key] += estimate[key]
        budget = _ledger(config, state).summary()
        _emit({"status": "worker_preview", "tasks": previews, "totals": totals,
               "would_fit_budget": all(totals[key] <= budget["remaining"][key] for key in totals),
               "calls_made": 0, "counts": queue.counts(),
               "next_command": "python -m oss_sweep worker"})
        return 0
    if queue.counts().get("queued", 0) or args.watch:
        readiness = diagnose(args.config, state)
        if not readiness["ready_for_inference"]:
            _emit(readiness, sys.stderr)
            return 2
        _rates(config)
        providers.validate_config(config["provider"])
    def runner(task):
        if not _JSON_OUTPUT.get():
            _emit({"status": "checking_task", "repository": task["repository"], "task_id": task["id"],
                   "note": "Checking the weekly budget before requesting a proposal."}, sys.stderr)
        events = []
        review_args = SimpleNamespace(task=None, dry_run=False, attempt="first")
        code = _review(review_args, config, state, events, task)
        return code, events[0]
    if args.watch and not _JSON_OUTPUT.get():
        _emit({"status": "waiting_for_work", "dispatch_seconds": args.max_seconds,
               "note": "Waiting for queued tasks. Press Ctrl+C to stop the worker."}, sys.stderr)
    summary = run_worker(queue, runner, **settings)
    summary["next_command"] = ("python -m oss_sweep budget" if summary["stop_reason"] == "budget_exhausted"
                               else "python -m oss_sweep queue")
    _emit(summary)
    if summary["stop_reason"] == "interrupted":
        return 130
    if any(result["status"] == "failed" for result in summary["results"]):
        return 2
    return 3 if any(result["status"] == "needs_review" for result in summary["results"]) else 0


def _selection_options(parser):
    parser.add_argument("repository", nargs="*", metavar="REPO", help="GitHub names/URLs; defaults to saved repositories")
    parser.add_argument("--group", action="append", default=[], help="Use a saved group; repeat to combine groups")
    parser.add_argument("--exclude", action="append", default=[], help="Exclude OWNER/REPO or OWNER/* from this invocation")
    parser.add_argument("--limit", type=int, default=20, help="Maximum selected repositories (default: 20, maximum: 100)")


def _parser():
    parser = argparse.ArgumentParser(prog="oss-sweep", description="Budgeted AI maintenance proposals for open source.",
        epilog=("New here? Try: python -m oss_sweep demo\n"
                "Then: python -m oss_sweep init   and   python -m oss_sweep doctor\n\n"
                "GitHub reads use GITHUB_TOKEN first. If it is unset or empty, they use GH_TOKEN."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("oss-sweep.toml"))
    parser.add_argument("--state-dir", type=Path, default=Path(".oss-sweep"))
    parser.add_argument("--repos-file", type=Path, help="Shareable repository registry (default: beside the configuration)")
    parser.add_argument("--json", action="store_true", help="Print structured JSON for scripts")
    commands = parser.add_subparsers(dest="command", required=True)
    managed = commands.add_parser("managed", help="Install a separate, self-updating launcher")
    install = managed.add_subparsers(dest="action", required=True).add_parser(
        "install", help="Fetch verified upstream source into a new private directory")
    install.add_argument("root", type=Path)
    install.add_argument("--gh", type=Path, help="GitHub CLI executable for scheduled monitoring")
    add_supervisor_parser(commands)
    add_bundle_parser(commands)
    gate.add_gate_parser(commands)
    monitor = commands.add_parser("monitor", help="Check authored GitHub PRs for new intervention requests")
    monitor.add_argument("--desktop", action="store_true")
    monitor.add_argument("--inbox", type=Path, help="Save a searchable local HTML report of active alerts")
    monitor.add_argument("--max-pages", type=int, default=10)
    monitor.add_argument("--skip-merged", action="store_true", help="Check open PRs only")
    monitor.add_argument("--include-drafts", action="store_true", help="Report intervention alerts on draft pull requests too")
    alerts = commands.add_parser("alerts", help="Read the local intervention inbox")
    alerts.add_argument("--all", action="store_true", help="Include resolved alerts")
    alerts.add_argument("--acknowledge", type=int, metavar="ID", help="Resolve one local post-merge alert by ID")
    triage = commands.add_parser("ci-triage", help="Classify failing checks on pull requests against the base branch (read-only)")
    triage.add_argument("prs", nargs="+", metavar="PR", help="OWNER/REPO#N or https://github.com/OWNER/REPO/pull/N")
    triage.add_argument("--peer-prs", type=int, default=0, metavar="N",
                        help="Compare checks without a base result with the N latest PRs by other authors (default 0, at most 20)")
    fleet = commands.add_parser("fleet", help="Partition a text inventory into stable per-PC repository lists")
    fleet.add_argument("inventory", type=Path)
    fleet.add_argument("--workers", type=int, required=True)
    fleet.add_argument("--batch-size", type=int, default=20)
    fleet.add_argument("--out", type=Path, required=True)
    skill = commands.add_parser("skill", help="Install the reusable OSS Sweep workflow for your coding agent")
    skill.add_argument("skill_action", choices=("show", "install"), nargs="?", default="show")
    skill.add_argument("--agent", choices=("codex", "claude", "antigravity"), default="codex")
    skill.add_argument("--path", type=Path, help="Override the skill's discovery directory")
    skill.add_argument("--source", type=Path, help="Override the portable source skill directory")
    skill.add_argument("--workspace", type=Path, help="Shared OSS Sweep data workspace (default: checkout or current directory)")
    initialize = commands.add_parser("init", help="Set up a local model and weekly allowance")
    initialize.add_argument("--provider", choices=("manual", "ollama", "openai"), default="manual")
    initialize.add_argument("--model", help="Name of an installed local model or available API model")
    initialize.add_argument("--weekly-tokens", type=int)
    initialize.add_argument("--weekly-usd", help="Estimated weekly USD allowance, for example 5.00")
    initialize.add_argument("--weekly-jobs", type=int)
    initialize.add_argument("--input-rate", help="API USD per million input tokens")
    initialize.add_argument("--output-rate", help="API USD per million output tokens")
    configure = commands.add_parser("configure", help="Change a model or allowance while keeping other settings")
    configure.add_argument("--provider", choices=("manual", "ollama", "openai"))
    configure.add_argument("--model")
    configure.add_argument("--weekly-tokens", type=int)
    configure.add_argument("--weekly-usd")
    configure.add_argument("--weekly-jobs", type=int)
    configure.add_argument("--input-rate")
    configure.add_argument("--output-rate")
    commands.add_parser("doctor", help="Check setup and show the next step; uses no inference")
    pr_limit = commands.add_parser("pr-limit", help="Check an author's GitHub pull request limit")
    pr_limit.add_argument("repo", metavar="OWNER/REPO")
    pr_limit.add_argument("--author", required=True, help="GitHub login to count")
    pr_limit.add_argument("--limit", required=True, type=int, help="Maximum pull requests in the selected window")
    pr_limit.add_argument("--since", help="Inclusive UTC start date or timestamp (default: current UTC day)")
    pr_design = commands.add_parser("pr-design", help="Check a maintainer's design agreement before a feature pull request")
    pr_design.add_argument("repo", metavar="OWNER/REPO")
    pr_design.add_argument("--issue", required=True, type=int, help="Issue that the pull request addresses")
    pr_design.add_argument("--agreement", required=True, help="URL of the issue or comment where a maintainer agreed on the design")
    pr_design.add_argument("--author", required=True, help="GitHub login that will open the pull request")
    discover = commands.add_parser("discover", help="Find a bounded set of public GitHub repositories")
    discovery_source = discover.add_mutually_exclusive_group(required=True)
    discovery_source.add_argument("--query", help="GitHub repository search query")
    discovery_source.add_argument("--starred-by", metavar="USER", help="Public repositories starred by a GitHub user")
    discover.add_argument("--limit", type=int, default=30)
    discover.add_argument("--start-page", type=int, default=1, help="First GitHub page for --starred-by")
    discover.add_argument("--start-offset", type=int, default=0, help="Number of raw entries to skip on the first starred page")
    star_window = discover.add_mutually_exclusive_group()
    star_window.add_argument("--new", action="store_true",
                             help=f"With --starred-by: stars added since the previous --new check (first: {_NEW_STAR_DAYS} days)")
    star_window.add_argument("--since", help="With --starred-by: stars added since this UTC date or timestamp")
    discover.add_argument("--out", type=Path)
    discover.add_argument("--save", action="store_true", help="Save candidates to your repository list")
    discover.add_argument("--group", help="Save candidates in this named group")
    repos = commands.add_parser("repos", help="Choose repositories by name, URL, file, or saved search")
    repos.set_defaults(repos_action="list")
    repos.add_argument("--group", default=None)
    actions = repos.add_subparsers(dest="repos_action")
    repos.set_defaults(repos_action="list")
    for name in ("add", "remove", "list", "import"):
        action = actions.add_parser(name, help={"add": "Save GitHub names or clone URLs", "remove": "Remove repositories from a group", "list": "Show saved groups", "import": "Import text, a JSON list, or saved discovery results"}[name])
        action.add_argument("--group", default=argparse.SUPPRESS)
        action.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if name in ("add", "remove"):
            action.add_argument("repositories", nargs="+", metavar="REPO")
        elif name == "import":
            action.add_argument("file", type=Path, help="One GitHub repository per line (# comments allowed), or JSON")
    prepare = commands.add_parser("prepare", help="Read pinned public source into a bounded task bundle")
    issues = commands.add_parser("issues", help="Scan GitHub issues and optionally prepare issue-linked fix proposals")
    issues.add_argument("repository", nargs="*", metavar="REPO", help="GitHub names/URLs; defaults to saved repositories")
    issues.add_argument("--group", action="append", default=[])
    issues.add_argument("--exclude", action="append", default=[], help="Exclude OWNER/REPO or OWNER/* from this invocation")
    issues.add_argument("--repo-limit", type=int, default=20, help="Maximum selected repositories (1–100)")
    issue_count = issues.add_mutually_exclusive_group()
    issue_count.add_argument("--all", action="store_true", help="Enumerate all matching issue pages, with resumable page limits")
    issue_count.add_argument("--limit", type=int, default=20, help="Maximum issues per repository when scanning (default: 20)")
    issues.add_argument("--state", choices=("open", "closed", "all"), default="open")
    issues.add_argument("--label", action="append", default=[], help="Require these labels; repeat or separate names with commas")
    issues.add_argument("--issue", type=int, action="append", default=[], help="Select an issue number directly; repeat for several")
    issues.add_argument("--prepare", action="store_true", help="Prepare bounded tasks for model review after scanning")
    issues.add_argument("--enqueue", action="store_true", help="Prepare tasks and add them to the budgeted worker queue")
    issues.add_argument("--skip-assigned", action="store_true",
                        help="Skip issues that are assigned or have unknown assignment status")
    issues.add_argument("--skip-linked-prs", action="store_true",
                        help="Skip issues with an open pull request linked to the work (requires GITHUB_TOKEN or GH_TOKEN)")
    issues.add_argument("--include-pr-title-references", action="store_true",
                        help="With --skip-linked-prs, show issue mentions from up to "
                             f"{PR_TITLE_SCAN_LIMIT} recently updated open PR titles per repository")
    issues.add_argument("--max-tasks", type=int, default=20,
                        help="Maximum preparation attempts or standalone link checks across repositories (1–1000)")
    issues.add_argument("--comments", type=int, default=3, help="Include up to this many comments per prepared issue (0–5)")
    issues.add_argument("--file", action="append", default=[], help="Explicit source file; otherwise use mentioned files and bounded source selection")
    issues.add_argument("--from-cache", action="store_true", help="Use cached issues without another backlog enumeration")
    issues.add_argument("--after-issue", metavar="REPO#NUMBER", help="Continue cached preparation or screening after this issue")
    issues.add_argument("--newest-first", action="store_true",
                        help="Start live scans at the newest end of GitHub creation order and read cached issues by descending number")
    issues.add_argument("--resume", action="store_true", help="Continue the saved scan for the same state, labels and order")
    issues.add_argument("--refresh", action="store_true", help="Explicitly regenerate previously prepared issue work")
    issues.add_argument("--max-pages", type=int, default=100, help="Maximum GitHub issue pages per repository this run (1–100)")
    issues.add_argument("--start-page", type=int, default=1)
    issues.add_argument("--start-offset", type=int, default=0)
    issues.add_argument("--dry-run", action="store_true", help="Preview without catalog, task, manifest or queue writes")
    issues.add_argument("--out", type=Path, help="Save the scan/preparation manifest here")
    _selection_options(prepare)
    prepare.add_argument("--kind", choices=KINDS, required=True)
    prepare.add_argument("--objective", required=True)
    prepare.add_argument("--target", default="")
    prepare.add_argument("--file", action="append", default=[])
    prepare.add_argument("--out", type=Path)
    prepare.add_argument("--enqueue", action="store_true", help="Add the prepared task directly to the local worker queue")
    upgrade = commands.add_parser("upgrade-libs", aliases=["upgrade-deps"], help="Prepare dependency-upgrade proposals for selected repositories")
    _selection_options(upgrade)
    upgrade.add_argument("--python", default="", help="Keep or add support for a Python minor version, for example 3.15")
    upgrade.add_argument("--package", action="append", default=[], help="Focus on a declared package; repeat or separate names with commas")
    upgrade.add_argument("--allow-major", action="store_true", help="Allow major-version migration proposals")
    upgrade.add_argument("--objective", default="", help="Additional project-specific upgrade requirements")
    upgrade.add_argument("--enqueue", action="store_true", help="Queue tasks for the budgeted worker")
    upgrade.add_argument("--dry-run", action="store_true", help="Inspect manifests and release evidence without saving or queueing tasks")
    upgrade.add_argument("--out", type=Path, help="Task destination when selecting one repository")
    registry_mode = upgrade.add_mutually_exclusive_group()
    registry_mode.add_argument("--offline", action="store_true", help="Skip package registries; source reads still use GitHub")
    registry_mode.add_argument("--check-latest", dest="offline", action="store_false", help="Check bounded stable-release metadata (default)")
    upgrade.set_defaults(offline=False)
    upgrade.add_argument("--max-lookups", type=int, default=20, help="Maximum registry requests across this invocation (0 to 100)")
    for command in (prepare, issues, upgrade):
        command.add_argument("--base-branch", metavar="BRANCH", help="Pin source from this GitHub branch instead of the default branch")
    export = commands.add_parser("export-task", help="Export a prompt for an external model; usage is untracked")
    export.add_argument("task", type=Path)
    export.add_argument("--out", type=Path)
    review = commands.add_parser("review", help="Request one proposal under the local weekly budget")
    review.add_argument("task", type=Path)
    review.add_argument("--dry-run", action="store_true")
    review.add_argument("--attempt", default="first")
    imported = commands.add_parser("import-result", help="Check an external JSON proposal; usage is untracked")
    imported.add_argument("task", type=Path)
    imported.add_argument("--result", type=Path, required=True)
    commands.add_parser("budget", help="Show the local weekly ledger")
    commands.add_parser("demo", help="Try the complete offline demonstration, with no account or tokens")
    enqueue = commands.add_parser("enqueue", help="Queue prepared task files or a directory of tasks")
    enqueue.add_argument("paths", nargs="+", type=Path)
    queue = commands.add_parser("queue", help="See work, retry budget-blocked tasks, or inspect interrupted work")
    queue.add_argument("action", nargs="?", default="list", choices=("list", "show", "retry", "cancel", "recover"))
    queue.add_argument("task_id", nargs="?")
    queue.add_argument("--limit", type=int, default=100)
    queue.add_argument("--status", choices=("queued", "running", "completed", "failed", "blocked", "interrupted", "needs_review", "cancelled"))
    queue.add_argument("--out", type=Path, help="For show: export the queued task snapshot")
    worker = commands.add_parser("worker", help="Review one queued task within your budget")
    worker.add_argument("--max-jobs", type=int, default=1, help="Stop after this many claimed tasks (default: 1)")
    worker.add_argument("--dry-run", action="store_true", help="Preview work without model calls or queue changes")
    worker.add_argument("--watch", action="store_true", help="Wait for new work until the dispatch time or job limit")
    worker.add_argument("--poll-seconds", type=float, default=5)
    worker.add_argument("--max-seconds", type=float, default=300, help="Dispatch time limit; does not terminate an in-flight request")
    feedback = commands.add_parser("pr-feedback", help="Read feedback on an author's previous GitHub pull requests")
    feedback.add_argument("repo", metavar="OWNER/REPO")
    feedback.add_argument("--author", required=True, help="Login of the pull request author")
    feedback.add_argument("--limit", type=int, default=5, help="Pull requests per search page (1–20)")
    feedback.add_argument("--page", type=int, default=1, help="GitHub search page, starting at 1")
    feedback.add_argument("--pull-request", type=int, action="append", default=[], metavar="NUMBER",
                          help="Read a known pull request directly. Repeat for up to 20 PRs.")
    feedback.add_argument("--max-pages", type=int, default=2, help="Pages per feedback source and pull request (1–10)")
    pr_search = commands.add_parser("pr-search", help="Find public PRs by a phrase in their titles or descriptions")
    pr_search.add_argument("repo", metavar="OWNER/REPO")
    pr_search.add_argument("phrase", help="One phrase or code identifier to search for")
    pr_search.add_argument("--limit", type=int, default=20, help="Pull requests per search page (1–50)")
    pr_search.add_argument("--page", type=int, default=1, help="GitHub search page, starting at 1")
    for command in dict.fromkeys(commands.choices.values()):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    return parser


def main(argv=None, *, managed_launcher=None):
    if sys.version_info < (3, 13):
        print("OSS Sweep requires Python 3.13 or newer. Select a supported interpreter or activate its virtual environment, then retry.", file=sys.stderr)
        return 2
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    if not arguments:
        parser.print_help()
        return 0
    args = parser.parse_args(arguments)
    config_path, state = args.config.resolve(), args.state_dir.resolve()
    output_token = _JSON_OUTPUT.set(args.json)
    try:
        if args.command == "managed":
            from .managed import install
            _emit(install(args.root, args.gh))
            return 0
        if args.command == "init":
            path = _atomic_write(config_path, _initial_config(args), overwrite=False)
            _emit({"status": "initialized", "config": str(path), "provider": args.provider,
                   "next_command": "python -m oss_sweep doctor"})
            return 0
        if args.command == "monitor":
            summary = monitor_pull_requests(
                state, desktop=args.desktop, max_pages=args.max_pages,
                inbox=args.inbox, include_drafts=args.include_drafts, skip_merged=args.skip_merged,
            )
            _emit(summary)
            return 0 if summary["status"] == "ok" else 2
        if args.command == "alerts":
            store = AlertStore(state)
            if args.acknowledge is not None:
                store.acknowledge(args.acknowledge)
            _emit({"status": "inbox", "alerts": store.list(active_only=not args.all)})
            return 0
        if args.command == "ci-triage":
            result = ci_triage.triage(args.prs, peer_prs=args.peer_prs)
            _emit(result)
            return 2 if any("error" in report for report in result["reports"]) else 0
        if args.command == "fleet":
            if args.out.exists():
                raise ValueError("Use a new output directory for this fleet plan")
            _emit(partition(args.inventory, args.out, args.workers, args.batch_size))
            return 0
        if args.command == "demo":
            return _demo(state)
        if args.command == "skill":
            return _skill_command(args, managed_launcher)
        if args.command == "doctor":
            result = diagnose(config_path, state)
            _emit(result)
            return 0 if result["ready_for_inference"] else 2
        if args.command == "queue":
            return _queue_command(args, state)
        if args.command == "repos":
            return _repos_command(args)
        if args.command == "pr-limit":
            if args.limit < 1:
                raise ValueError("--limit must be positive")
            now = datetime.now(timezone.utc)
            client = GitHubClient()
            if args.since is None:
                today = now.date()
                opened = client.count_pull_requests(args.repo, args.author, today)
                if datetime.now(timezone.utc).date() != today:
                    raise ValueError("The UTC date changed during the limit check. Run it again.")
                window = {"utc_date": today.isoformat()}
            else:
                since = _utc_since(args.since)
                through = now.isoformat(timespec="seconds").replace("+00:00", "Z")
                opened = client.count_pull_requests_since(args.repo, args.author, since, through)
                window = {"since": since, "through": through}
            remaining = max(0, args.limit - opened)
            _emit({"status": "pr_limit_checked", "repository": args.repo, "author": args.author,
                   **window, "opened": opened, "limit": args.limit, "remaining": remaining})
            return 0 if remaining else 1
        if args.command == "pr-design":
            client = GitHubClient()
            target = {"repository": args.repo, "issue": args.issue}
            try:
                agreement = client.design_agreement(args.repo, args.issue, args.agreement, args.author)
            except DesignAgreementError as error:
                _emit({"status": "design_not_agreed", **target, "error": str(error)})
                return 1
            _emit({"status": "design_agreed", **target, **agreement})
            return 0
        if args.command == "discover":
            client = GitHubClient()
            checkpoints = None
            windowed = args.new or args.since is not None
            if args.starred_by is None:
                if args.start_page != 1 or args.start_offset or windowed:
                    raise ValueError("--start-page, --start-offset, --new and --since require --starred-by")
                found = client.discover(args.query, args.limit)
            elif not windowed:
                found = client.starred(args.starred_by, args.limit, start_page=args.start_page, start_offset=args.start_offset)
            elif args.start_page != 1 or args.start_offset:
                raise ValueError("--new and --since start at the newest star; omit --start-page and --start-offset")
            elif args.since is not None:
                found = client.starred_since(args.starred_by, _utc_since(args.since), limit=args.limit)
            else:
                checkpoints = StarCheckpoint(state)
                previous = checkpoints.load(args.starred_by)
                start = datetime.now(timezone.utc) - timedelta(days=_NEW_STAR_DAYS)
                window = previous or {"start": _utc_since(start.isoformat(timespec="seconds")), "seen": []}
                found = client.starred_since(args.starred_by, window["start"], seen=window["seen"], limit=args.limit)
            if args.save or args.group is not None:
                store = _repo_store(args)
                saved = store.add([item["repository"] for item in found["repositories"]], args.group or "default")
                found.update(saved_group=saved["group"], saved_count=len(saved["added"]), registry=str(store.path))
            if args.out:
                found["output"] = str(_write_json(args.out, found))
            if checkpoints is not None:
                # Advance only after the group and output hold this batch.
                found["checkpoint"] = {"path": str(checkpoints.path), "first_check": previous is None,
                                       "saved": checkpoints.advance(args.starred_by, previous, found["next_window"])}
            _emit(found)
            return 0
        if args.command == "pr-feedback":
            result = read_pull_request_feedback(GitHubClient(), args.repo, args.author, limit=args.limit,
                                                page=args.page, max_pages=args.max_pages,
                                                numbers=args.pull_request)
            _emit(result)
            return 0 if result["complete"] else 2
        if args.command == "pr-search":
            result = GitHubClient().search_pull_requests(args.repo, args.phrase, limit=args.limit, page=args.page)
            _emit(result)
            return 2 if result["incomplete_results"] else 0
        planning = args.command in ("gate", "bundle", "issues", "prepare", "export-task", "import-result", "enqueue", *_UPGRADE_COMMANDS)
        using_default_limits = planning and not config_path.is_file()
        if args.command == "gate" and using_default_limits:
            live = (args.action in ("authorize", "publish")
                    or (args.action == "issue" and not args.offline and not args.template)
                    or (args.action == "permissions" and args.verify))
            if live:
                raise ValueError(f"Missing operator policy at {config_path}. Check --config or run init")
        if not config_path.is_file() and not planning:
            raise ValueError(f"No configuration at {config_path}. Start with: python -m oss_sweep init")
        config = tomllib.loads(DEFAULT_CONFIG) if using_default_limits else load_config(config_path)
        if args.command == "gate":
            return gate.gate_command(args, config, state)
        if args.command == "bundle":
            return bundle_command(args, config, state)
        if args.command in ("prepare", "issues", *_UPGRADE_COMMANDS):
            configured_exclusions = config.get("repositories", {}).get("exclude", [])
            args.exclude = [*configured_exclusions, *args.exclude]
        if args.command == "configure":
            return _configure(args, config_path, config)
        if args.command == "prepare":
            return _prepare_campaign(args, config, state, using_default_limits=using_default_limits)
        elif args.command == "issues":
            return _issue_campaign(args, config, state, using_default_limits=using_default_limits)
        elif args.command in _UPGRADE_COMMANDS:
            return _upgrade_campaign(args, config, state, using_default_limits=using_default_limits)
        elif args.command == "enqueue":
            return _enqueue(args.paths, config, state)
        elif args.command == "supervise":
            return supervisor_command(args, config, state)
        elif args.command == "worker":
            return _worker_command(args, config, state)
        elif args.command == "export-task":
            task = _read_task(args.task, config["limits"])
            destination = args.out or state / "exports" / f"{task['id']}.prompt.txt"
            path = _atomic_write(destination, providers.SYSTEM_PROMPT + "\n\n" +
                                 build_prompt(task, config["limits"]["max_context_bytes"]))
            _emit({"status": "task_exported", "task_id": task["id"], "prompt": str(path),
                   "usage_tracked": False, "note": "External model usage is outside this local ledger."})
        elif args.command == "review":
            return _review(args, config, state)
        elif args.command == "import-result":
            task = _read_task(args.task, config["limits"])
            return _save_result(state, task, _read_text(args.result), "manual-" + uuid4().hex[:12],
                                {"tracked": False, "provider": "manual", "accounting": "external_usage_untracked"})
        elif args.command == "budget":
            summary = _ledger(config, state).summary()
            summary["ledger"] = str(state / "budget.sqlite3")
            _emit(summary)
        return 0
    except (ValueError, OSError, sqlite3.Error, GitHubError, providers.ProviderError, InvalidOperation) as error:
        if args.command in ("pr-feedback", "pr-search"):
            _emit({"status": "error", "error": str(error), "next_command": f"python -m oss_sweep {args.command} --help"},
                  sys.stderr)
            return 2
        message = (f"Configuration already exists at {config_path}. Check setup with: python -m oss_sweep doctor"
                   if isinstance(error, FileExistsError) else str(error))
        event = {"status": "error", "error": message}
        if args.command == "pr-limit":
            event["next_command"] = ("Retry the GitHub limit check before opening a pull request."
                                     if isinstance(error, GitHubError) else "python -m oss_sweep pr-limit --help")
        elif args.command == "pr-design":
            event["next_command"] = ("Retry the design check before opening a feature pull request."
                                     if isinstance(error, GitHubError) else "python -m oss_sweep pr-design --help")
        elif not config_path.is_file() and args.command not in (
            "managed", "demo", "skill", "monitor", "alerts", "ci-triage", "fleet", "gate", "bundle",
            "discover", "pr-feedback", "queue", "repos", "issues", "prepare", "export-task",
            "import-result", "enqueue", *_UPGRADE_COMMANDS,
        ):
            event["next_command"] = "python -m oss_sweep init"
        elif isinstance(error, FileNotFoundError):
            event["error"] = f"File not found: {error.filename}. Use the task or result path printed by the previous command."
            event["next_command"] = "python -m oss_sweep prepare --help"
        elif args.command == "queue":
            event["next_command"] = "python -m oss_sweep queue"
        elif args.command == "repos":
            event["next_command"] = "python -m oss_sweep repos --help"
        elif args.command == "skill":
            event["next_command"] = "python -m oss_sweep skill --help"
        elif args.command == "ci-triage":
            event["next_command"] = "python -m oss_sweep ci-triage --help"
        _emit(event, sys.stderr)
        return 2
    except KeyboardInterrupt:
        _emit({"status": "error", "error": "Interrupted; any started inference was charged conservatively."}, sys.stderr)
        return 2
    finally:
        _JSON_OUTPUT.reset(output_token)
