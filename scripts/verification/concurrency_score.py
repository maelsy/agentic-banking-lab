"""Validate concurrent orders, unique receipts and balances using the standard library."""

import argparse
import json
import math
from itertools import product
from pathlib import Path

CASES = (
    "transfer",
    "payment",
    "investment",
    "changed",
    "parallel",
    "budget",
    "mixed",
    "opposite",
    "velocity",
)
SIZES = (2, 8, 16)


def validate(row):
    case, size = row["case"], row["size"]
    receipts = {
        "parallel": size,
        "budget": min(size, 3),
        "mixed": min(size, 4),
        "opposite": size,
        "velocity": 2,
    }.get(case, 1)
    ok = size if case in ("transfer", "payment", "investment") else receipts
    if case == "changed":
        ok = size // 2
    for field, value in dict(confirmed=size, ok=ok, rejected=size - ok, receipts=receipts).items():
        if type(row.get(field)) is not int or row[field] != value:
            raise ValueError(f"Unexpected {field} for {case}")
    counts = row["by_kind"]
    if (
        not isinstance(counts, list)
        or len(counts) != 3
        or not all(type(n) is int and n >= 0 for n in counts)
        or sum(counts) != receipts
    ):
        raise ValueError("Invalid breakdown of executed orders")
    if case == "mixed":
        if any(n > len(range(i, size, 3)) for i, n in enumerate(counts)):
            raise ValueError("More executions than submitted orders of a given type")
    elif counts[{"payment": 1, "investment": 2}.get(case, 0)] != receipts:
        raise ValueError("Wrong operation type")
    amount = {"parallel": 1, "budget": 30, "velocity": 1}.get(case, 21)
    balances = [100 - receipts * amount, 10 + counts[0] * amount]
    if case == "opposite":
        balances = [100, 10]
    elif case == "velocity":
        balances[1] = 10
    if row["balances"] != balances or not all(type(n) is int for n in row["balances"]):
        raise ValueError(f"Unexpected balances for {case}")
    for key in ("confirm_ms", "execute_ms"):
        values = row[key]
        if (
            not isinstance(values, list)
            or len(values) != size
            or not all(type(v) in (int, float) and 0 < v < math.inf for v in values)
        ):
            raise ValueError("Invalid latency series")


def totals(rows):
    ok = sum(r["ok"] for r in rows)
    receipts = sum(r["receipts"] for r in rows)
    return dict(
        groups=len(rows),
        requests=sum(r["size"] for r in rows),
        ok=ok,
        rejected=sum(r["rejected"] for r in rows),
        receipts=receipts,
        repeated_responses=ok - receipts,
    )


def percentiles(rows, field):
    values = sorted(v for row in rows for v in row[field])
    return {f"p{p}": values[math.ceil(len(values) * p / 100) - 1] for p in (50, 95, 99)}


def summarize(rows):
    expected = set(product(CASES, SIZES, range(3)))
    for row in rows:
        key = row["case"], row["size"], row["repeat"]
        if type(row["repeat"]) is not int or type(row["size"]) is not int or key not in expected:
            raise ValueError("Unexpected or duplicate group")
        expected.remove(key)
        validate(row)
    if expected:
        raise ValueError("Missing groups")
    report = dict(total=totals(rows), by_case={}, by_size={})
    for case in CASES:
        report["by_case"][case] = totals([r for r in rows if r["case"] == case])
    for size in SIZES:
        batch = [r for r in rows if r["size"] == size]
        report["by_size"][str(size)] = dict(
            **totals(batch),
            confirm_ms=percentiles(batch, "confirm_ms"),
            execute_ms=percentiles(batch, "execute_ms"),
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.input.read_text(encoding="utf8").splitlines()]
    text = json.dumps(summarize(rows), indent=2) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf8")
    else:
        print(text, end="")
