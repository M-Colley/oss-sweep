# Performance evidence

Use `--kind performance` when preparing a [task](FLEET.md) that should preserve correct outputs while reducing a measured cost or increasing throughput. The gate requires passing correctness checks and suites on both revisions. A bugfix task still requires a failing regression on the base. Keep the existing rules for independent review, feature agreement and maintainer consent.

## Collect comparable measurements

1. Specify the metric, unit, input, minimum acceptable median gain and largest tolerable regression in any pair before measuring. Include a realistic workload. Report setup costs, changed behavior and small-input or memory tradeoffs under `limitations`.
2. Run `python -m oss_sweep gate prepare task.json --checkout ./project --head HEAD_SHA`. Copy the supplied identity into each benchmark record at collection time. It covers the project, task, base commit, head commit and patch SHA-256.
3. Use trusted, isolated Linux and Windows workers. Collect [clean test receipts](CLEAN_RUN.md) in performance mode for correctness and suite checks. Record benchmark pairs separately. On each host keep hardware, dependencies, warmup and fixture fixed. Compare the output against a reference, record the comparison and any tolerance, and run the relevant suite on both revisions. Save the raw measurements, harness and test logs as the platform artifact.
4. Record 3 to 10,000 pairs on each host. In `paired` mode group each base run with a matched head run. In `alternating` mode reverse execution order every pair to limit drift. Always store each pair as `[base, head]`. Keep outliers. Three pairs suffice to exercise the format. Use enough runs to characterize variation in the real workload.
5. Add the `performance` plan and per-platform `benchmark` records illustrated below to the prepared evidence form. Keep `failure` empty. Record `before_exit` and `after_exit` for the correctness command, and `base_suite_exit` and `suite_exit` for the suite. All four must be integer zero. Collect a fresh review and measurements whenever the patch or a revision changes.

## Render a local table

```sh
python -m oss_sweep.performance evidence.json --review review.json --input fixture.bin
python -m oss_sweep gate check task.json --checkout ./project --head HEAD_SHA --review review.json --evidence evidence.json
```

The first command streams the fixture through SHA-256 and compares its digest to both benchmark records and the plan. It checks the supplied approval and identities, then prints Markdown. The gate recomputes the identity from Git, compares the recorded digests and inserts the table into the draft. The local `gate check` validates recorded digests. The [publication coordinator](PUBLICATION.md) verifies the fixture bytes using `--input` and requires the plan to pin `verification_sha256` from the inspected check output. Both commands rely on the operator to verify the recorded commands, reviewer identity, comparison and logs. They do not execute recorded commands or publish results.

For `lower`, gain is `100 * (base - head) / base`. For `higher`, gain is `100 * (head - base) / base`. The base must be positive. The head may be zero. Each platform must meet `min_gain_pct` on the median of the individual gains. The worst pair must stay at or above `-max_regression_pct`. The range shows observed variation. These checks do not establish statistical significance. Keep thresholds tied to user impact and expected measurement noise.

## Offline example

Save this as `example.py` and run `python example.py` from the repository root with the package available. The example uses synthetic observations and identifiers in a temporary directory. It only demonstrates the report format.

```python
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from oss_sweep import gate, performance

identity = {
    "project": "https://github.com/example/project",
    "base": "a" * 40, "head": "b" * 40,
    "task_id": "c" * 24, "patch_sha256": "d" * 64,
}
review, evidence = gate.templates(identity)
review.update(reviewer="demo-reviewer", verdict="approve", reason="Synthetic example.")
fixture = b"example\n" * 100
digest = sha256(fixture).hexdigest()
evidence.update(
    author="demo-author",
    performance={
        "metric": "Elapsed time", "unit": "ms", "direction": "lower",
        "workload": "Synthetic example with 100 repeated rows",
        "input_sha256": digest, "min_gain_pct": 10, "max_regression_pct": 5,
    },
)
for platform, run in evidence["runs"].items():
    pairs = [[100, 90], [10, 10.5], [20, 15]] if platform == "linux" else [
        [100, 80], [110, 99], [90, 72]
    ]
    run.update(
        environment=f"Synthetic {platform} with Python 3.14",
        regression="python compare.py", before_exit=0, after_exit=0,
        suite="python -m unittest", base_suite_exit=0, suite_exit=0,
        artifact=f"https://example.org/{platform}/log",
        benchmark={
            "identity": identity, "input_sha256": digest,
            "command": "python bench.py fixture.bin", "method": "alternating",
            "pairs": pairs, "outputs_match": True,
            "correctness": "Synthetic comparison of 100 identical rows.",
        },
    )
with TemporaryDirectory() as directory:
    root = Path(directory)
    (root / "fixture.bin").write_bytes(fixture)
    for name, data in [("review", review), ("evidence", evidence)]:
        (root / name).write_text(json.dumps(data), encoding="utf-8")
    performance.main([
        str(root / "evidence"), "--review", str(root / "review"),
        "--input", str(root / "fixture.bin"),
    ])
```

| Platform | Pairs | Base median | Head median | Median paired gain | Gain range |
| --- | ---: | ---: | ---: | ---: | ---: |
| Linux | 3 | 20 | 15 | 10% | -5% to 25% |
| Windows | 3 | 100 | 80 | 20% | 10% to 20% |

The Linux medians differ by 25%. The three paired gains are 10%, -5% and 25%, so the median paired gain is 10%. Change 10.5 to 10.6 in the Linux samples to see the gate reject a 6% regression.
