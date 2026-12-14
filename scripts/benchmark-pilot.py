#!/usr/bin/env python3
"""Measure repeatable OSS Sweep paths with synthetic data and local temporary files."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oss_sweep.fleet import CachedSource, partition  # noqa: E402
from oss_sweep.tasks import attach_issue, build_prompt, task_id  # noqa: E402


REPOSITORIES = 5000
BATCH_SIZE = 20
UNIQUE_BLOBS = 128
WARM_ROUNDS = 3
STAMP = "2026-11-15T12:00:00+00:00"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def measure(action, *, traced=False):
    if traced:
        tracemalloc.start()
    start = perf_counter_ns()
    try:
        result = action()
        elapsed_ms = (perf_counter_ns() - start) / 1_000_000
        peak = tracemalloc.get_traced_memory()[1] if traced else None
        return result, elapsed_ms, peak
    finally:
        if traced:
            tracemalloc.stop()


def read_plan(directory, expected, reported):
    owners = {}
    for path in sorted(directory.glob("*.json")):
        worker = path.name.split("-batch-", 1)[0]
        batch = json.loads(path.read_text(encoding="utf-8"))["groups"]["default"]
        require(1 <= len(batch) <= BATCH_SIZE, "Unexpected batch size")
        for repository in batch:
            require(repository not in owners, "Repository appears more than once")
            owners[repository] = worker
    require(set(owners) == expected, "Plan must cover the inventory exactly")
    counts = Counter(owners.values())
    require(
        reported["unique_repositories"] == len(expected)
        and all(
            counts[worker] == count for worker, count in reported["assignments"].items()
        ),
        "Plan files disagree with reported worker counts",
    )
    return owners


def fleet_benchmark(root, repeats):
    rows = [
        f"fixture-{index % 125:03d}/project-{index:05d}"
        for index in range(REPOSITORIES)
    ]
    expected = set(rows)
    inventory = root / "inventory.txt"
    inventory.write_text("\n".join(rows) + "\n", encoding="utf-8")
    reversed_inventory = root / "reversed-inventory.txt"
    reversed_inventory.write_text("\n".join(reversed(rows)) + "\n", encoding="utf-8")
    outcomes = {}
    for workers in (10, 20):
        baseline = None
        timings = []
        for repeat in range(repeats):
            out = root / f"fleet-{workers}-{repeat}"
            result, elapsed, _ = measure(
                lambda: partition(inventory, out, workers, BATCH_SIZE)
            )
            timings.append(round(elapsed, 3))
            assignments = read_plan(out, expected, result)
            if baseline is None:
                baseline = assignments
            else:
                require(assignments == baseline, "Repeat changed repository ownership")

        traced_out = root / f"fleet-{workers}-traced"
        traced_result, _, peak = measure(
            lambda: partition(reversed_inventory, traced_out, workers, BATCH_SIZE),
            traced=True,
        )
        require(
            read_plan(traced_out, expected, traced_result) == baseline,
            "Row order changed ownership",
        )

        expanded_path = root / f"fleet-{workers + 1}-expanded"
        expanded_result = partition(inventory, expanded_path, workers + 1, BATCH_SIZE)
        expanded = read_plan(expanded_path, expected, expanded_result)
        new_worker = f"pc-{workers + 1:02}"
        moved = {
            repository
            for repository in expected
            if baseline[repository] != expanded[repository]
        }
        require(
            moved
            and moved
            == {
                repository
                for repository in expected
                if expanded[repository] == new_worker
            },
            "Adding a worker must move repositories exclusively to that worker",
        )
        counts = list(traced_result["assignments"].values())
        outcomes[str(workers)] = {
            "median_ms": round(median(timings), 3),
            "samples_ms": timings,
            "peak_traced_python_bytes": peak,
            "batch_files": len(list(traced_out.glob("*.json"))),
            "repositories_per_worker": traced_result["assignments"],
            "min_repositories_per_worker": min(counts),
            "max_repositories_per_worker": max(counts),
            "add_one_worker": {
                "moved": len(moved),
                "unchanged": REPOSITORIES - len(moved),
                "fraction_moved": round(len(moved) / REPOSITORIES, 6),
                "all_moves_to_new_worker": True,
            },
        }
    return outcomes


def blob_id(content):
    raw = content.encode("utf-8")
    return hashlib.sha1(
        b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
    ).hexdigest()


class FakeSource:
    """Count calls at the remote interface and return bytes from local fixtures."""

    def __init__(self, bodies):
        self.bodies = bodies
        self.blob_requests = 0
        self.snapshot_requests = 0

    def snapshot(self, repo):
        self.snapshot_requests += 1
        return repo

    def blob(self, repo, sha, max_bytes):
        content = self.bodies[sha]
        require(
            len(content.encode("utf-8")) <= max_bytes,
            "Fake response exceeded the byte limit",
        )
        self.blob_requests += 1
        return content


def cache_pass(database, traced=False):
    texts = [
        f"# Fixture {index:03d}\n" + f"value_{index:03d} = {index}\n" * 56
        for index in range(UNIQUE_BLOBS)
    ]
    bodies = {blob_id(text): text for text in texts}
    require(len(bodies) == UNIQUE_BLOBS, "Cache fixture must use distinct blobs")
    fake = FakeSource(bodies)

    def read(repo, rounds):
        source = CachedSource(fake, database)
        for _ in range(rounds):
            require(
                source.snapshot(repo) == repo,
                "Snapshot lookup must reach the backing client",
            )
            for sha, expected in bodies.items():
                require(
                    source.blob(repo, sha, 4096) == expected,
                    "Cache run changed blob contents",
                )

    _, cold_ms, cold_peak = measure(lambda: read("fixture/cold", 1), traced=traced)
    require(
        fake.blob_requests == UNIQUE_BLOBS and fake.snapshot_requests == 1,
        "Unexpected cold cache calls",
    )
    _, warm_ms, warm_peak = measure(
        lambda: read("fixture/warm", WARM_ROUNDS), traced=traced
    )
    require(
        fake.blob_requests == UNIQUE_BLOBS
        and fake.snapshot_requests == 1 + WARM_ROUNDS,
        "Warm cache must reuse every SHA while forwarding snapshot lookups",
    )
    return cold_ms, warm_ms, cold_peak, warm_peak


def cache_benchmark(root, repeats):
    times = [cache_pass(root / f"cache-{repeat}.sqlite3") for repeat in range(repeats)]
    _, _, cold_peak, warm_peak = cache_pass(root / "cache-traced.sqlite3", traced=True)
    cold = [round(item[0], 3) for item in times]
    warm = [round(item[1], 3) for item in times]
    return {
        "distinct_shas": UNIQUE_BLOBS,
        "cold": {
            "blob_reads": UNIQUE_BLOBS,
            "fake_blob_requests": UNIQUE_BLOBS,
            "fake_snapshot_requests": 1,
            "median_ms": round(median(cold), 3),
            "samples_ms": cold,
            "peak_traced_python_bytes": cold_peak,
        },
        "warm": {
            "blob_reads": UNIQUE_BLOBS * WARM_ROUNDS,
            "fake_blob_requests": 0,
            "fake_snapshot_requests": WARM_ROUNDS,
            "median_ms": round(median(warm), 3),
            "samples_ms": warm,
            "peak_traced_python_bytes": warm_peak,
        },
    }


def prompt_benchmark():
    repo = "fixture/statistics"
    url = f"https://github.com/{repo}"
    issue_url = url + "/issues/7"
    contents = {
        "src/statistics.py": "def average(values):\n    return sum(values) // len(values)\n",
        "tests/test_statistics.py": (
            "from statistics_module import average\n\n\ndef test_mean():\n"
            "    assert average([2, 4]) == 3\n"
        ),
        "README.md": "# Fixture library\n\nThe moyenne function reports the arithmetic mean.\n",
        "CONTRIBUTING.md": "Run the regression tests and document any public behavior changes.\n",
        "pyproject.toml": '[project]\nname = "fixture-statistics"\nrequires-python = ">=3.13"\n',
    }
    task = {
        "schema_version": 1,
        "repository": repo,
        "repository_url": url,
        "base_sha": "a" * 40,
        "kind": "bugfix",
        "target": "",
        "objective": "Preserve the fractional part of the arithmetic mean.",
        "files": [
            {"path": path, "blob_sha": blob_id(text), "content": text}
            for path, text in contents.items()
        ],
        "hints": ["Check exact and fractional arithmetic means."],
        "validation_status": "not_run",
        "created_at": STAMP,
    }
    task["id"] = task_id(task)
    comments = [
        "The fractional part disappears for two positive values.",
        "The same result occurs on both supported operating systems.",
        "An even division should continue to produce its current value.",
    ]
    task = attach_issue(
        task,
        {
            "number": 7,
            "url": issue_url,
            "title": "Fractional mean is truncated",
            "body": "The mean of 1 and 2 is 1.5. The current result is 1.\nExpected: 1.5.",
            "state": "open",
            "labels": ["bug", "numerics"],
            "updated_at": STAMP,
            "body_truncated": False,
            "comments_total": len(comments),
            "comments_complete": True,
            "comments": [
                {
                    "url": issue_url + f"#issuecomment-{100 + index}",
                    "body": body,
                    "updated_at": STAMP,
                    "body_truncated": False,
                }
                for index, body in enumerate(comments)
            ],
        },
    )
    compact = build_prompt(task)
    prefix, marker, compact_json = compact.rpartition("\n\nTASK_JSON:\n")
    require(bool(marker), "Prompt lacks the task JSON marker")
    pretty_json = json.dumps(task, ensure_ascii=True, sort_keys=True, indent=2)
    require(
        json.loads(compact_json) == json.loads(pretty_json) == task,
        "Prompt task objects differ",
    )
    pretty_bytes = len((prefix + marker + pretty_json).encode("utf-8"))
    compact_bytes = len(compact.encode("utf-8"))
    require(
        compact_bytes < pretty_bytes,
        "Compact prompt should be smaller than pretty JSON",
    )
    return {
        "task_files": len(contents),
        "issue_comments": len(comments),
        "pretty_utf8_bytes": pretty_bytes,
        "compact_utf8_bytes": compact_bytes,
        "bytes_saved": pretty_bytes - compact_bytes,
        "fraction_bytes_saved": round((pretty_bytes - compact_bytes) / pretty_bytes, 6),
        "identical_instructions_and_task": True,
        "token_counts": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=3)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="oss-sweep-benchmark-") as folder:
        root = Path(folder)
        report = {
            "method": {
                "inventory_repositories": REPOSITORIES,
                "fleet_batch_size": BATCH_SIZE,
                "timing_repeats": args.repeats,
                "timing": "Untraced local wall time. Fleet timings include reading the inventory and writing the batch files.",
                "memory": "Separate tracemalloc trial. Values cover traced Python allocations.",
                "cache": "Serial reads against temporary SQLite databases. Warm trials reopen each populated cache and read all SHAs three times for a second repository. Backing responses are in-memory fixtures with zero simulated network latency.",
                "prompt": "Production prompt compared with the same instruction prefix and the same task serialized with indent=2. Byte counts include the task banner and exclude provider wrappers.",
                "token_counts": "Unavailable in this standard-library benchmark.",
            },
            "environment": {
                "os": platform.system(),
                "architecture": platform.machine(),
                "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version,
            },
            "fleet": fleet_benchmark(root, args.repeats),
            "sha_cache": cache_benchmark(root, args.repeats),
            "prompt": prompt_benchmark(),
        }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
