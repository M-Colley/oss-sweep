"""Local CLI: discover, prepare, budget and save proposals without executing them."""

import argparse
from contextvars import ContextVar
from datetime import datetime, timezone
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
from .config import DEFAULT_CONFIG, load_config, update_config
from .github import GitHubClient, GitHubError
from . import providers
from .proposals import check_diff, parse_proposal
from .tasks import KINDS, build_prompt, campaign_hints, prepare_task, task_id, validate_task
from .queue import TaskQueue
from .worker import run_worker, validate_options
from .diagnostics import diagnose
from .presentation import render
from .repositories import RepositoryStore


MAX_INPUT_BYTES = 2 * 1024 * 1024
_MAX_INT = 2**63 - 1
_JSON_OUTPUT = ContextVar("oss_sweep_json_output", default=False)
_UPGRADE_COMMANDS = ("upgrade-libs", "upgrade-deps")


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
        else:
            # A hard link atomically creates a destination without overwriting it.
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path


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


def _review(args, config, state, result_sink=None, queued_task=None):
    task = _read_task(args.task, config["limits"]) if queued_task is None else _check_task_limits(queued_task, config["limits"])
    prompt = build_prompt(task, config["limits"]["max_context_bytes"])
    rates = _rates(config)
    maximum_output = config["limits"]["max_output_tokens"]
    estimated_input = len((providers.SYSTEM_PROMPT + prompt).encode("utf-8")) + 2048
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
    reservation = ledger.reserve(reserved_tokens, reserved_cost, job_key)
    route = f"{settings['kind']}-{attempt}-{hashlib.sha256(job_key.encode()).hexdigest()[:12]}"
    provenance = {"provider": settings["kind"], "model": model, "attempt": attempt,
                  "reservation_id": reservation, "reserved_tokens": reserved_tokens,
                  "reserved_microusd": reserved_cost}
    try:
        result = providers.complete(settings, prompt, maximum_output)
    except providers.ProviderError as failure:
        if failure.input_tokens is not None and failure.output_tokens is not None:
            usage = _usage(failure.input_tokens, failure.output_tokens, rates)
            ledger.settle(reservation, usage["total_tokens"], usage["microusd"])
            usage["overrun"] = usage["total_tokens"] > reserved_tokens or usage["microusd"] > reserved_cost
        else:
            ledger.fail_closed(reservation)
            usage = {"tracked": True, "accounting": "full_reservation_charged_usage_unknown",
                     "total_tokens": reserved_tokens, "microusd": reserved_cost, "overrun": None}
        usage.update(provenance)
        return _save_result(state, task, "", route, usage, str(failure), result_sink=result_sink)
    except (Exception, KeyboardInterrupt):
        ledger.fail_closed(reservation)
        raise
    usage = _usage(result.input_tokens, result.output_tokens, rates)
    ledger.settle(reservation, usage["total_tokens"], usage["microusd"])
    usage.update(provenance)
    usage["overrun"] = usage["total_tokens"] > reserved_tokens or usage["microusd"] > reserved_cost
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


def _skill_command(args):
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
    result = install_skill(source, destination, project_root=project_root,
                           workspace=args.workspace.expanduser().resolve() if args.workspace else None)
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
    client = GitHubClient()
    events, failures = [], []
    for repository in repositories:
        try:
            task = prepare_task(client, repository, args.kind, args.objective, args.target, args.file, config["limits"])
            path = _write_json(args.out or state / "tasks" / f"{task['id']}.json", task)
            event = {"status": "task_prepared", "task_id": task["id"], "task": str(path),
                     "repository": task["repository"], "base_sha": task["base_sha"],
                     "kind": task["kind"], "target": task["target"],
                     "files": [file["path"] for file in task["files"]], "hints": task["hints"],
                     "tree_truncated": task["tree_truncated"], "omitted_count": len(task["omitted"]),
                     "tests": "not_run", "commands_executed": False, "using_default_limits": using_default_limits}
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
                                           target_python=args.python, objective=objective.strip())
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
    parser.add_argument("--exclude", action="append", default=[], help="Exclude a repository from this invocation")
    parser.add_argument("--limit", type=int, default=20, help="Maximum selected repositories (default: 20, maximum: 100)")


def _parser():
    parser = argparse.ArgumentParser(prog="oss-sweep", description="Budgeted AI maintenance proposals for open source.",
        epilog="New here? Try: python -m oss_sweep demo\nThen: python -m oss_sweep init   and   python -m oss_sweep doctor",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("oss-sweep.toml"))
    parser.add_argument("--state-dir", type=Path, default=Path(".oss-sweep"))
    parser.add_argument("--repos-file", type=Path, help="Shareable repository registry (default: beside the configuration)")
    parser.add_argument("--json", action="store_true", help="Print structured JSON for scripts")
    commands = parser.add_subparsers(dest="command", required=True)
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
    discover = commands.add_parser("discover", help="Search a bounded set of public GitHub repositories")
    discover.add_argument("--query", required=True)
    discover.add_argument("--limit", type=int, default=30)
    discover.add_argument("--out", type=Path)
    discover.add_argument("--save", action="store_true", help="Save search results to your repository list")
    discover.add_argument("--group", help="Save search results in this named group")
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
    for command in dict.fromkeys(commands.choices.values()):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    return parser


def main(argv=None):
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
        if args.command == "init":
            path = _atomic_write(config_path, _initial_config(args), overwrite=False)
            _emit({"status": "initialized", "config": str(path), "provider": args.provider,
                   "next_command": "python -m oss_sweep doctor"})
            return 0
        if args.command == "demo":
            return _demo(state)
        if args.command == "skill":
            return _skill_command(args)
        if args.command == "doctor":
            result = diagnose(config_path, state)
            _emit(result)
            return 0 if result["ready_for_inference"] else 2
        if args.command == "queue":
            return _queue_command(args, state)
        if args.command == "repos":
            return _repos_command(args)
        if args.command == "discover":
            found = GitHubClient().discover(args.query, args.limit)
            if args.save or args.group is not None:
                store = _repo_store(args)
                saved = store.add([item["repository"] for item in found["repositories"]], args.group or "default")
                found.update(saved_group=saved["group"], saved_count=len(saved["added"]), registry=str(store.path))
            if args.out:
                found["output"] = str(_write_json(args.out, found))
            _emit(found)
            return 0
        planning = args.command in ("prepare", "export-task", "import-result", "enqueue", *_UPGRADE_COMMANDS)
        using_default_limits = planning and not config_path.is_file()
        if not config_path.is_file() and not planning:
            raise ValueError(f"No configuration at {config_path}. Start with: python -m oss_sweep init")
        config = tomllib.loads(DEFAULT_CONFIG) if using_default_limits else load_config(config_path)
        if args.command == "configure":
            return _configure(args, config_path, config)
        if args.command == "prepare":
            return _prepare_campaign(args, config, state, using_default_limits=using_default_limits)
        elif args.command in _UPGRADE_COMMANDS:
            return _upgrade_campaign(args, config, state, using_default_limits=using_default_limits)
        elif args.command == "enqueue":
            return _enqueue(args.paths, config, state)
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
        message = (f"Configuration already exists at {config_path}. Check setup with: python -m oss_sweep doctor"
                   if isinstance(error, FileExistsError) else str(error))
        event = {"status": "error", "error": message}
        if not config_path.is_file() and args.command not in ("demo", "skill", "discover", "queue", "repos", "prepare", "export-task", "import-result", "enqueue", *_UPGRADE_COMMANDS):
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
        _emit(event, sys.stderr)
        return 2
    except KeyboardInterrupt:
        _emit({"status": "error", "error": "Interrupted; any started inference was charged conservatively."}, sys.stderr)
        return 2
    finally:
        _JSON_OUTPUT.reset(output_token)
