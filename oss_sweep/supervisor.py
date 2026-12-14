"""Run one bounded pass for an OS scheduler. Never replay an ambiguous call."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
import time
from types import SimpleNamespace

from .budget import BudgetExceeded, DuplicateJob
from .queue import TaskQueue
from .worker import validate_options


_OWNER = "oss-sweep-supervisor-v1"
_BACKOFF = (15 * 60, 60 * 60)


def add_supervisor_parser(commands):
    parser = commands.add_parser(
        "supervise", help="Run a restartable, budgeted batch for a local scheduler"
    )
    parser.add_argument(
        "--max-jobs", type=int, default=5, help="Maximum dispatches in this pass"
    )
    parser.add_argument(
        "--max-seconds", type=float, default=300, help="Dispatch deadline in seconds"
    )
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="Show new intervention alerts on the desktop",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Clear a provider stop or recheck a changed weekly budget",
    )


def _now():
    return datetime.now(timezone.utc)


@contextmanager
def _exclusive(state):
    """Use a separate SQLite writer lock. The OS releases it on process exit."""
    state.mkdir(parents=True, exist_ok=True)
    with closing(
        sqlite3.connect(state / "supervisor.lock", timeout=0, isolation_level=None)
    ) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            yield False
        else:
            yield True


def _provider_id(config):
    provider = config["provider"]
    route = [provider.get(k) for k in ("kind", "model", "base_url", "api_key_env")]
    return hashlib.sha256(json.dumps(route).encode()).hexdigest()


def _load_pause(schedule):
    from . import cli

    if not schedule.exists():
        return {}
    try:
        saved = json.loads(cli._read_text(schedule))
        if (
            saved["reason"] not in ("budget_wait", "provider_limit", "provider_stop")
            or type(saved["retries"]) is not int
            or not 0 <= saved["retries"] <= len(_BACKOFF)
            or not re.fullmatch("[a-f0-9]{24}", saved["task_id"])
            or not re.fullmatch("[a-f0-9]{64}", saved["route"])
        ):
            raise ValueError
        if saved["reason"] != "provider_stop" or "retry_at" in saved:
            if datetime.fromisoformat(saved["retry_at"]).tzinfo is None:
                raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValueError(
            "Invalid supervisor checkpoint. Inspect supervisor.json and the queue before resuming."
        ) from None
    return saved


def supervisor_command(args, config, state):
    from . import cli
    from .alerts import AlertStore

    validate_options(max_jobs=args.max_jobs, max_seconds=args.max_seconds)
    with _exclusive(state) as acquired:
        if not acquired:
            cli._emit({"status": "supervisor_busy", "processed": 0})
            return 0
        alerts = AlertStore(state, desktop=args.desktop)
        queue = TaskQueue(state / "queue.sqlite3")
        summary = _run(args, config, state, queue, alerts)
        cli._emit(summary)
        if summary["stop_reason"] == "interrupted":
            return 130
        if summary["stop_reason"] in ("provider_stop", "setup_needed", "route_changed"):
            return 2
        return 3 if summary["attention"] else 0


def _run(args, config, state, queue, alerts):
    from . import cli

    deadline = time.monotonic() + args.max_seconds
    schedule = state / "supervisor.json"
    route = _provider_id(config)
    results, attention = [], []

    def summary(reason, **extra):
        return {
            "status": "supervisor_finished",
            "stop_reason": reason,
            "processed": len(results),
            "results": results,
            "attention": attention,
            "counts": queue.counts(),
            **extra,
        }

    def notify(task_id, message):
        attention.append(task_id)
        alerts.record(
            "worker:task:" + task_id,
            f"{message} Inspect queue show {task_id} and budget.",
        )

    # Only the single supervisor owns these claims. Leave interactive workers alone.
    for task_id in queue.running_ids(_OWNER):
        queue.recover(task_id)
        notify(
            task_id,
            "Worker stopped during a claim. Check for an existing result and unresolved charges.",
        )

    pause = _load_pause(schedule)
    if pause:
        if pause["reason"] == "provider_stop":
            alerts.record(
                "worker:provider",
                f"Review the stopped provider and charges for {pause['task_id']}. Then run supervise --resume.",
            )
            if not args.resume or (
                "retry_at" in pause
                and _now() < datetime.fromisoformat(pause["retry_at"])
            ):
                return summary(
                    "provider_stop",
                    task_id=pause["task_id"],
                    retry_at=pause.get("retry_at"),
                    next_command="python -m oss_sweep supervise --resume",
                )
            pause = {}
            schedule.unlink()
            alerts.resolve("worker:provider")
        elif pause["reason"] == "provider_limit" or not args.resume:
            if _now() < datetime.fromisoformat(pause["retry_at"]):
                return summary(
                    pause["reason"],
                    task_id=pause["task_id"],
                    retry_at=pause["retry_at"],
                )

    if not pause and not queue.counts()["queued"]:
        return summary("queue_empty")
    readiness = cli.diagnose(args.config, state)
    if not readiness["ready_for_inference"]:
        alerts.record(
            "worker:setup",
            "Worker setup failed. Run python -m oss_sweep doctor on this PC.",
        )
        return summary(
            "setup_needed",
            checks=readiness["checks"],
            next_command="python -m oss_sweep doctor",
        )
    alerts.resolve("worker:setup")
    if pause and pause["route"] != route:
        if queue.get(pause["task_id"])["status"] == "blocked":
            alerts.record(
                "worker:route",
                "The provider changed during a wait. Restore it or cancel the blocked task.",
            )
            return summary("route_changed", task_id=pause["task_id"])
        pause = {}
        schedule.unlink()
    alerts.resolve("worker:route")

    while len(results) < args.max_jobs:
        if time.monotonic() >= deadline:
            return summary("time_limit")
        claimed = queue.claim(_OWNER, resume_id=pause.get("task_id"))
        retries = pause.get("retries", 0)
        if pause:
            # Remove a completed wait after claiming. If the process dies here,
            # the next pass quarantines the claim before inspecting this file.
            schedule.unlink()
            pause = {}
            if claimed is None:
                continue
        if claimed is None:
            return summary("queue_empty")
        task_id = claimed["id"]
        attempt = f"rate-retry-{retries}" if retries else "first"
        events = []
        review = SimpleNamespace(task=None, dry_run=False, attempt=attempt)
        event, error, stop, retry_at = {}, None, None, None
        try:
            code = cli._review(review, config, state, events, claimed["task"])
            event = events[0]
            wait = event["usage"].get("retry_after_seconds")
            if code == 2 and wait is not None and retries < len(_BACKOFF):
                delay = max(wait, _BACKOFF[retries])
                retry_at = (_now() + timedelta(seconds=delay)).isoformat()
                retries += 1
                status, stop = "blocked", "provider_limit"
                error = f"Provider declined this request. Next supervised attempt at {retry_at}."
            elif code == 2:
                status, stop = "failed", "provider_stop"
                error = "Provider failed or exhausted retries. Check the model, quota and charges before resuming."
                if wait:
                    retry_at = (_now() + timedelta(seconds=wait)).isoformat()
            elif code != 0:
                status = "needs_review"
                error = "The proposal failed local validation."
            else:
                status = "completed"
        except BudgetExceeded as exc:
            status = "blocked"
            if exc.retry_at:
                retry_at = exc.retry_at
                stop = "budget_wait"
                error = f"Weekly limit reached before inference. Next supervised check at {retry_at}."
            else:
                error = (
                    "The request exceeds the weekly cap after outstanding reservations."
                )
        except DuplicateJob:
            status = "needs_review"
            error = "This attempt already has a reservation or result."
        except KeyboardInterrupt:
            status, stop = "needs_review", "interrupted"
            error = "Interrupted during a claim. Usage may have occurred."
        except Exception:
            status, stop = "needs_review", "provider_stop"
            error = "Review stopped unexpectedly. Check worker setup, saved results and charges."

        checkpoint = {}
        if stop in ("provider_limit", "budget_wait", "provider_stop"):
            checkpoint = {
                "reason": stop,
                "task_id": task_id,
                "route": route,
                "retries": retries,
            }
            if retry_at:
                checkpoint["retry_at"] = retry_at
            # Persist the wait before releasing the claim. A crash between
            # the two writes leaves a running claim, which cannot be replayed.
            cli._write_json(schedule, checkpoint)
        queue.finish(task_id, _OWNER, status, result=event, error=error)
        item = {"id": task_id, "status": status, "attempt": attempt}
        if event.get("report"):
            item["report"] = event["report"]
        results.append(item)
        if stop == "provider_stop":
            alerts.record(
                "worker:provider",
                f"{error} Inspect queue show {task_id}, then run supervise --resume.",
            )
        elif error and not checkpoint:
            notify(task_id, error)
        elif status == "completed":
            alerts.resolve("worker:task:" + task_id)
        if stop:
            return summary(
                stop,
                **{
                    k: checkpoint[k] for k in ("task_id", "retry_at") if k in checkpoint
                },
            )
    return summary("max_jobs")
