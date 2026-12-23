"""Recompute the four treatment groups from the stage 6 JSONL file."""

import argparse
import json
import math
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import product
from pathlib import Path
from statistics import median

TOOLS = {"transfer": "transfers", "service_payment": "payments"}
MODES = list(product(("true", "threshold"), (False, True)))
CASES = set(product(TOOLS, ("10", "19.99", "20", "40"), range(6)))


def timings(rows, field):
    values = sorted(row[field] for row in rows)
    return {
        "n": len(values),
        "median_ms": round(median(values), 3),
        "p95_ms": values[math.ceil(0.95 * len(values)) - 1],
    }


def paired_times(group, baseline, count):
    # Match the same operation, amount and repetition before comparing latency.
    differences = [
        baseline[case]["ms"] - row["ms"] for case, row in group.items() if row["requests"] == count
    ]
    return {
        "n": len(differences),
        "faster": sum(delta > 0 for delta in differences),
        "median_saved_ms": round(median(differences), 3),
    }


def score(rows):
    groups = defaultdict(dict)
    for row in rows:
        mode = row["policy"], row["join"]
        case = action, amount, repeat = row["action"], row["amount"], row["repeat"]
        if mode not in MODES or type(row["join"]) is not bool or case not in CASES:
            raise ValueError(f"Unknown case or mode {case} {mode}")
        if case in groups[mode]:
            raise ValueError(f"Duplicate {case} {mode}")
        expected = 1 if (repeat + int(action == "service_payment")) % 3 == 0 else 2
        if row["requests"] != expected or len(row["outcomes"]) != expected:
            raise ValueError(f"Wrong number of requests {case} {mode}")
        if not 0 < row["ms"] <= row["total_ms"] < math.inf:
            raise ValueError(f"Invalid duration {case} {mode}")
        if type(row["staff"]) is not bool or any(
            type(n) is not int or n < 1 for n in row["calls"].values()
        ):
            raise ValueError(f"Invalid counters {case} {mode}")
        groups[mode][case] = row

    summary = []
    for policy, join in MODES:
        group = groups[policy, join]
        if group.keys() != CASES:
            raise ValueError(f"Incomplete series for {policy}, join={join}")
        sample = list(group.values())
        calls = Counter()
        outcomes = Counter()
        extra = missed = wrong_debits = bad_calls = 0
        for (action, amount, _), row in group.items():
            required = policy == "true" or Decimal(amount) >= 20
            extra += row["staff"] and not required
            missed += required and not row["staff"]
            wrong_debits += row["entries"] != 1 or Decimal(row["debit"]) != Decimal(amount)
            calls.update(row["calls"])
            outcomes.update(row["outcomes"])
            n = 1 if join else row["requests"]
            expected = {"intents": 1, "confirm": 1, "approval-check": n, TOOLS[action]: n}
            if required:
                expected.update(confirm=2, review=2)
            bad_calls += row["calls"] != expected

        stops = sum(outcomes[k] for k in ("denied", "confirmation", "changed", "staff"))
        errors = outcomes["unavailable"] + outcomes["error"]
        if stops + errors + outcomes["success"] != outcomes.total():
            raise ValueError("Unknown outcome")
        summary.append(
            {
                "policy": policy,
                "join": join,
                "orders": len(sample),
                "requests": outcomes.total(),
                "staff": sum(row["staff"] for row in sample),
                "unnecessary_reviews": extra,
                "missed_reviews": missed,
                "false_stops": stops,
                "technical_errors": errors,
                "wrong_debits": wrong_debits,
                "unexpected_call_counts": bad_calls,
                "calls": dict(sorted(calls.items())),
                "bank_calls": calls.total(),
                "authorized_phase": timings(sample, "ms"),
                "single": timings([r for r in sample if r["requests"] == 1], "ms"),
                "concurrent_pair": timings([r for r in sample if r["requests"] == 2], "ms"),
                "total": timings(sample, "total_ms"),
            }
        )
        if join:
            baseline = groups[policy, False]
            summary[-1]["paired_vs_separate"] = {
                "single": paired_times(group, baseline, 1),
                "concurrent_pair": paired_times(group, baseline, 2),
            }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = score(map(json.loads, args.input.read_text(encoding="utf8").splitlines()))
    report = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf8")
    else:
        print(report)
