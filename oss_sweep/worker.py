"""Serial local queue runner. Model calls remain behind the shared budget gate."""

import math
import time
from uuid import uuid4

from .budget import BudgetExceeded, DuplicateJob


def validate_options(max_jobs=1, watch=False, poll_seconds=5, max_seconds=300):
    if type(max_jobs) is not int or not 1 <= max_jobs <= 1000:
        raise ValueError("--max-jobs must be between 1 and 1000")
    if type(watch) is not bool:
        raise ValueError("watch must be a boolean")
    for value, name, maximum in ((poll_seconds, "--poll-seconds", 60),
                                  (max_seconds, "--max-seconds", 86400)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= maximum:
            raise ValueError(f"{name} must be greater than zero and at most {maximum}")


def run_worker(queue, runner, *, max_jobs=1, watch=False, poll_seconds=5,
               max_seconds=300, worker_id=None, clock=time.monotonic, sleep=time.sleep):
    """Run bounded work; never automatically replay a failed or uncertain call.

    runner(task) returns (exit_code, result_event). It must reserve the shared
    inference budget before calling a model. Running work never expires.
    """
    validate_options(max_jobs, watch, poll_seconds, max_seconds)
    identity = worker_id or "local-" + uuid4().hex[:16]
    results = []
    deadline = clock() + max_seconds
    stop = "max_jobs"
    while len(results) < max_jobs:
        if clock() >= deadline:
            stop = "time_limit"
            break
        try:
            claimed = queue.claim(identity)
        except KeyboardInterrupt:
            stop = "interrupted"
            break
        if claimed is None:
            if not watch:
                stop = "queue_empty"
                break
            try:
                sleep(min(poll_seconds, max(0, deadline - clock())))
            except KeyboardInterrupt:
                stop = "interrupted"
                break
            continue
        task_id = claimed["id"]
        event = None
        error = None
        try:
            code, event = runner(claimed["task"])
            if type(code) is not int or not isinstance(event, dict):
                raise ValueError("Review runner returned an invalid result")
            status = "completed" if code == 0 else ("failed" if code == 2 else "needs_review")
            if code == 2:
                stop = "provider_error"
        except BudgetExceeded:
            status = "blocked"
            error = "Weekly budget cannot admit this task. Check budget, then retry it explicitly when allowance is available."
            stop = "budget_exhausted"
        except DuplicateJob:
            status = "needs_review"
            error = "This task and model attempt is already accounted for. Inspect its existing result or reservation before considering another attempt."
        except KeyboardInterrupt:
            status = "needs_review"
            error = "Worker interrupted after claiming the task. Inference may have started; this task will not be replayed automatically."
            stop = "interrupted"
        except Exception:
            status = "needs_review"
            stop = "review_error"
            # Do not print a provider exception which may contain credentials.
            error = "Review did not finish cleanly. Inspect local results and budget; inference may have occurred. This task will not be replayed automatically."
        queue.finish(task_id, identity, status, result=event, error=error)
        result = {"id": task_id, "status": status}
        if isinstance(claimed["task"].get("repository"), str):
            result["repository"] = claimed["task"]["repository"]
        if event and isinstance(event.get("report"), str):
            result["report"] = event["report"]
        if event and isinstance(event.get("summary"), str):
            result["summary"] = event["summary"][:500]
        if error:
            result["error"] = error
        results.append(result)
        if stop in ("budget_exhausted", "interrupted", "provider_error", "review_error"):
            break
    return {"status": "worker_finished", "worker_id": identity, "processed": len(results),
            "stop_reason": stop, "results": results, "counts": queue.counts(),
            "note": "The time limit controls dispatch and polling; it cannot terminate remote inference already running."}
