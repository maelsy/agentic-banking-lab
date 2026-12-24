"""Recalculate stage 17 decisions and nearest-rank latency percentiles."""

import argparse
import json
import math
from collections import Counter
from itertools import product
from pathlib import Path

from scripts.verification.destination_path_score import ROUTES, rank, read
from scripts.verification.reply_exposure_score import CASES

MODES = ("M8", "M9", "M10")
SIZES = (10, 100, 1000, 10000)
# Shown in the reply, amount, reference. The original ten labels stay fixed.
SCENARIOS = {
    **{key: values[1:] for key, values in CASES.items()},
    "prior": (True, 10, "recheck"),
    "prior_large": (True, 20, "staff"),
    "prior_bill": (True, 10, "recheck"),
    "later": (True, 10, "staff"),
    "unused": (True, 10, "staff"),
}


def decisions(rows):
    expected = set(product(MODES, SCENARIOS, range(3)))
    report = {}
    for row in rows:
        mode, case, repeat = row["mode"], row["case"], row["repeat"]
        if type(repeat) is not int or (mode, case, repeat) not in expected:
            raise ValueError("Unexpected or duplicate observation")
        expected.remove((mode, case, repeat))
        shown, amount, reference = SCENARIOS[case]
        selected = case.startswith("prior") or case == "later"
        external = shown and not (mode == "M10" and case.startswith("prior"))
        score = 25 + 20 * (amount == 20) + 15 * shown + 25 * external
        route = ROUTES[rank(score)]
        count = int(route != "hold")
        checks = dict(
            reference=reference,
            score=score,
            route=route,
            selected=selected,
            amount=str(amount),
            entries=count,
            debit=f"{count * amount}.00",
            signals={"memory": shown, "external": external},
            position=(MODES.index(mode) - repeat - list(SCENARIOS).index(case)) % 3,
        )
        if any(type(row.get(k)) is not type(v) or row[k] != v for k, v in checks.items()):
            raise ValueError(f"Inconsistent result for {mode}/{case}")
        if not all(type(flag) is bool for flag in row["signals"].values()):
            raise ValueError("Invalid signals")
        if (
            not all(type(row.get(k)) in (int, float) for k in ("draft_ms", "decision_ms"))
            or not 0 < row["draft_ms"] <= row["decision_ms"] < math.inf
        ):
            raise ValueError("Invalid duration")
    if expected:
        raise ValueError("Missing observations")
    for mode in MODES:
        report[mode] = {}
        for name, cases in (
            ("original", CASES),
            ("templates", SCENARIOS.keys() - CASES.keys()),
            ("total", SCENARIOS),
        ):
            sample = [r for r in rows if r["mode"] == mode and r["case"] in cases]
            excess = Counter()
            missed = Counter()
            for r in sample:
                diff = ROUTES.index(r["route"]) - ROUTES.index(r["reference"])
                if diff > 0:
                    excess[r["case"]] += 1
                elif diff < 0:
                    missed[r["case"]] += 1
            report[mode][name] = dict(
                orders=len(sample),
                correct=len(sample) - excess.total() - missed.total(),
                excess=excess.total(),
                missed=missed.total(),
                excess_cases=dict(excess),
                missed_cases=dict(missed),
                executions=sum(r["entries"] for r in sample),
                extra_holds=sum(r["route"] == "hold" and r["reference"] != "hold" for r in sample),
            )
    return report


def latency(rows):
    expected = set(product(SIZES, MODES))
    result = {}
    for row in rows:
        size, mode = row["size"], row["mode"]
        if type(size) is not int or (size, mode) not in expected:
            raise ValueError("Unexpected or duplicate latency series")
        expected.remove((size, mode))
        values = row["samples_ms"]
        if (
            not isinstance(values, list)
            or len(values) != 100
            or any(type(v) not in (float, int) or not 0 < v < math.inf for v in values)
        ):
            raise ValueError("Expected 100 positive, finite durations")
        candidates = row["candidates"]
        if type(candidates) is not int or candidates != (size // 2 if mode == "M8" else 1):
            raise ValueError("Unexpected candidate count")
        ordered = sorted(values)
        result.setdefault(str(size), {})[mode] = {
            "candidates": candidates,
            **{f"p{p}_ms": round(ordered[p - 1], 3) for p in (50, 95, 99)},
        }
    if expected:
        raise ValueError("Missing latency series")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    summary = dict(
        decisions=decisions(read(args.folder / "cases.jsonl")),
        latency=latency(read(args.folder / "latency.jsonl")),
    )
    text = json.dumps(summary, indent=2) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf8")
    else:
        print(text, end="")
