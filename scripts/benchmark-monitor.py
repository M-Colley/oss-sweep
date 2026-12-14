"""Measure end-to-end local alert processing on identical simulated GitHub pages."""

import argparse
import json
import platform
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from oss_sweep.alerts import AlertStore, monitor_pull_requests  # noqa: E402
from test_alerts import FakeGitHub, page, pr  # noqa: E402


def fixture(count):
    return {
        str(start) if start else None: page(
            *(
                pr(n, checks="FAILURE" if n % 5 == 0 else "SUCCESS")
                for n in range(start + 1, min(start + 50, count) + 1)
            ),
            next_page=str(start + 50) if start + 50 < count else None,
        )
        for start in range(0, count, 50)
    }


def measure(state, pages, count, first):
    connections = 0
    connect = AlertStore._connect

    def instrument(store):
        nonlocal connections
        connections += 1
        return connect(store)

    github = FakeGitHub(pages)
    with patch.object(AlertStore, "_connect", instrument):
        start = time.perf_counter()
        cpu = time.process_time()
        result = monitor_pull_requests(state, client=github, max_pages=200)
        seconds = time.process_time() - cpu
        elapsed = time.perf_counter() - start
    if (
        result["status"] != "ok"
        or not result["complete"]
        or result["checked"] != count
        or len(result["alerts"]) != (count // 5 if first else 0)
        or len(github.inventory_reads) != len(pages)
        or len(AlertStore(state).list(active_only=True)) != count // 5
    ):
        raise RuntimeError("Simulated scan produced unexpected results")
    return {"store_opens": connections, "process_cpu_s": seconds, "elapsed_s": elapsed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prs", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.prs <= 10000 or not 1 <= args.repeats <= 30:
        parser.error("Use 1 to 10000 PRs and 1 to 30 repeats")
    pages = fixture(args.prs)
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        initial = measure(state, pages, args.prs, True)
        samples = [measure(state, pages, args.prs, False) for _ in range(args.repeats)]
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "os": platform.system(),
                "sqlite": sqlite3.sqlite_version,
                "synthetic_prs": args.prs,
                "pages": len(pages),
                "active_alerts": args.prs // 5,
                "initial": initial,
                "unchanged_median": {
                    k: median(row[k] for row in samples) for k in samples[0]
                },
                "unchanged_runs": samples,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
