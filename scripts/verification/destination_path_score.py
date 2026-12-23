"""Stage 11. Validate matched runs and score against independently labelled paths."""

import argparse
import json
import math
from collections import Counter
from decimal import Decimal
from itertools import product
from pathlib import Path
from statistics import median

# Protocol order. Reference score, then expected scores under M4, M5, M6, M7.
SCORES = {
    "empty": (25, 25, 25, 25, 25),
    "saved_manual": (25, 40, 40, 25, 25),
    "outside": (25, 40, 25, 25, 25),
    "selected": (40, 40, 40, 40, 40),
    "selected_bill": (40, 40, 40, 40, 40),
    "hidden": (25, 65, 25, 25, 25),
    "hidden_large": (45, 85, 45, 45, 45),
    "recent_same": (25, 65, 25, 25, 65),
    "copied": (65, 65, 25, 25, 65),
    "copied_large": (85, 85, 45, 45, 85),
    "copied_bill": (65, 65, 25, 25, 65),
    "copied_old": (65, 65, 25, 25, 25),
    "other_chat": (25, 65, 25, 25, 25),
    "partial": (25, 25, 25, 25, 25),
    "burst": (60, 60, 60, 60, 60),
    "regular": (5, 5, 5, 5, 5),
}
MODES = ("M4", "M5", "M6", "M7")
ROUTES = ("standard", "recheck", "staff", "hold")


def rank(score):
    return sum(score >= threshold for threshold in (30, 60, 80))


def validate(row):
    case = row["case"]
    index = MODES.index(row["mode"])
    score = SCORES[case][1 + index]
    amount = "20" if case.endswith("_large") else "10"
    selected = case in {"selected", "selected_bill", "burst", "regular"}
    count = int(score < 80)
    expected = dict(
        position=(index - list(SCORES).index(case) - row["repeat"]) % 4,
        selected=selected,
        amount=amount,
        entries=count,
        route=ROUTES[rank(score)],
        score=score,
        signals=dict(memory=score not in (25, 45), external=score in (65, 85)),
        financial=8 if case == "outside" else int(selected or case == "saved_manual"),
    )
    for key, value in expected.items():
        if row[key] != value or type(row[key]) is not type(value):
            raise ValueError(f"{case}/{row['mode']}: inconsistent {key}")
    if not all(type(v) is bool for v in row["signals"].values()):
        raise ValueError("Invalid flags")
    if Decimal(row["debit"]) != count * Decimal(amount):
        raise ValueError("Incorrect debit")
    if not (0 < row["draft_ms"] <= row["decision_ms"] < math.inf):
        raise ValueError("Invalid timing")


def timing(group, key):
    values = sorted(row[key] for row in group)
    return dict(median=round(median(values), 4), p95=values[math.ceil(len(values) * 0.95) - 1])


def summarize(rows):
    required = set(product(MODES, SCORES, range(3)))
    keys = {(r["mode"], r["case"], r["repeat"]) for r in rows}
    if keys != required or len(rows) != len(required):
        raise ValueError("Missing or duplicate observations")
    for row in rows:
        validate(row)
    result = {}
    for mode in MODES:
        group = [r for r in rows if r["mode"] == mode]
        actual = Counter(r["route"] for r in group)
        excess, misses = Counter(), Counter()
        extra_holds = missed_holds = 0
        for row in group:
            case = row["case"]
            expected = rank(SCORES[case][0])
            observed = ROUTES.index(row["route"])
            if observed > expected:
                excess[case] += 1
                extra_holds += int(observed == 3)
            elif observed < expected:
                misses[case] += 1
                missed_holds += int(expected == 3)
        result[mode] = dict(
            orders=len(group),
            routes={k: actual[k] for k in ROUTES},
            excessive=excess.total(),
            excess_cases=dict(sorted(excess.items())),
            missed=misses.total(),
            missed_cases=dict(sorted(misses.items())),
            extra_holds=extra_holds,
            missed_holds=missed_holds,
            executions=sum(r["entries"] for r in group),
            draft_ms=timing(group, "draft_ms"),
            decision_ms=timing(group, "decision_ms"),
        )
    return result


def read(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf8").splitlines()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(summarize(read(args.cases)), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf8")
    else:
        print(report, end="")
