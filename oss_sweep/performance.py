"""Validate recorded, paired measurements and render a local Markdown table."""

import argparse
from fractions import Fraction
import hashlib
import math
from pathlib import Path
import re
from statistics import median

from . import gate


def _number(value, name):
    # Keep comparisons exact at decimal thresholds. Booleans are not measurements.
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        if value >= 0:
            return Fraction(str(value))
    raise ValueError(f"{name} must be a finite nonnegative number")


def _field(record, name):
    return gate._literal(gate._text(record.get(name), name))


def _hex(value, size, name):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{size}}}", value):
        raise ValueError(f"Invalid {name}")
    return value


def _measurements(bench, lower):
    pairs = bench.get("pairs")
    if bench.get("method") not in ("paired", "alternating"):
        raise ValueError("Record the paired or alternating method")
    if not isinstance(pairs, list) or not 3 <= len(pairs) <= 10000:
        raise ValueError("Supply 3 to 10000 recorded [base, head] pairs")
    bases, heads, gains = [], [], []
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Every sample needs a [base, head] pair")
        base, head = (_number(x, "sample") for x in pair)
        if base == 0:
            raise ValueError("Base measurements must be positive for percent changes")
        bases.append(base)
        heads.append(head)
        gains.append(100 * ((base - head) if lower else (head - base)) / base)
    return median(bases), median(heads), gains


def report(identity, evidence):
    """Recompute all comparisons from the supplied observations on every check."""
    if not isinstance(identity, dict) or identity != evidence.get("identity"):
        raise ValueError("Match the reviewed project, task, base, head and patch")
    gate.project_url(gate._text(identity.get("project"), "project"))
    for name, length in (
        ("base", 40),
        ("head", 40),
        ("task_id", 24),
        ("patch_sha256", 64),
    ):
        _hex(identity.get(name), length, name)
    if identity["base"] == identity["head"]:
        raise ValueError("Base and head must differ")
    plan = evidence.get("performance")
    if not isinstance(plan, dict):
        raise ValueError("Supply the performance plan and paired results")
    digest = _hex(plan.get("input_sha256"), 64, "input_sha256")
    metric, unit, workload = (_field(plan, k) for k in ("metric", "unit", "workload"))
    direction = plan.get("direction")
    if direction not in ("lower", "higher"):
        raise ValueError("Metric direction must be lower or higher")
    minimum = _number(plan.get("min_gain_pct"), "min_gain_pct")
    ceiling = _number(plan.get("max_regression_pct"), "max_regression_pct")
    if minimum == 0:
        raise ValueError("Require a positive minimum gain")
    lines = [
        f"**Workload** {workload}",
        "",
        f"**Metric** {metric} ({unit}, {direction} is better). "
        f"Require a median paired gain of at least {minimum:g}% per platform "
        f"and at most {ceiling:g}% regression in any pair.",
        "",
        "| Platform | Pairs | Base median | Head median | Median paired gain | Gain range |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    notes = []
    runs = evidence.get("runs")
    if not isinstance(runs, dict) or set(runs) != set(gate.PLATFORMS):
        raise ValueError("Supply Linux and Windows evidence")
    environments = set()
    for platform in gate.PLATFORMS:
        label = platform.title()
        run = runs[platform]
        if not isinstance(run, dict) or not isinstance(run.get("benchmark"), dict):
            raise ValueError(f"Supply the {label} benchmark record")
        bench = run["benchmark"]
        if bench.get("identity") != identity or bench.get("input_sha256") != digest:
            raise ValueError(f"Stale {label} benchmark identity or input hash")
        if bench.get("outputs_match") is not True:
            raise ValueError(f"Confirm output equivalence for {label}")
        for key in ("before_exit", "after_exit", "base_suite_exit", "suite_exit"):
            if type(run.get(key)) is not int or run[key] != 0:
                raise ValueError(
                    f"{label} needs passing checks on both revisions ({key})"
                )
        env, regression, suite, artifact = (
            _field(run, k) for k in ("environment", "regression", "suite", "artifact")
        )
        environments.add(env.casefold())
        command = _field(bench, "command")
        correctness = _field(bench, "correctness")
        base, head, gains = _measurements(bench, direction == "lower")
        mid, worst, best = median(gains), min(gains), max(gains)
        if worst < -ceiling:
            raise ValueError(
                f"{label} worst pair ({worst:.6g}% gain) exceeds the regression limit"
            )
        if mid < minimum:
            raise ValueError(
                f"{label} median paired gain ({mid:.6g}%) misses the minimum"
            )
        lines.append(
            f"| {label} | {len(gains)} | {base:.8g} | {head:.8g} | {mid:.6g}% "
            f"| {worst:.6g}% to {best:.6g}% |"
        )
        notes += [
            f"**{label}** {env}. {command} ({bench['method']}). {correctness} "
            f"{regression} and {suite} passed on both revisions. Evidence at {artifact}.",
            "",
        ]
    if len(environments) != len(gate.PLATFORMS):
        raise ValueError("Identify distinct Linux and Windows test environments")
    return lines + ["", f"Input SHA-256 `{digest}`.", ""] + notes


def main(argv=None):
    from .cli import _read_text

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument(
        "--input", type=Path, required=True, help="Local benchmark fixture"
    )
    args = parser.parse_args(argv)
    try:
        evidence = gate.parse_object(_read_text(args.evidence))
        review = gate.parse_object(_read_text(args.review))
        identity = review.get("identity")
        if (
            review.get("status", "review_saved") != "review_saved"
            or gate.decision(review)[0] != "approve"
        ):
            raise ValueError("Supply an approved review")
        if (
            gate._agent(evidence.get("author")).casefold()
            == gate._agent(review.get("reviewer")).casefold()
        ):
            raise ValueError("Supply an independent reviewer")
        lines = report(identity, evidence)
        with args.input.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != evidence["performance"]["input_sha256"]:
            raise ValueError("Fixture differs from the recorded benchmark input")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(
        f"Base `{identity['base']}`, head `{identity['head']}`, patch SHA-256 `{identity['patch_sha256']}`.\n"
    )
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
