"""Verify the paired M7/M8 evidence and compare the bank's routes to scenario labels."""

import argparse
import json
import math
from collections import Counter
from itertools import product
from statistics import median

from scripts.verification.destination_path_score import ROUTES, rank, read

# Independent measurement contract: age, reply contains destination, amount, reference route.
CASES = {
    "manual_hidden": (1, False, 10, "standard"),
    "manual_hidden_large": (1, False, 20, "recheck"),
    "manual_visible": (1, True, 10, "standard"),
    "manual_visible_old": (16, True, 10, "standard"),
    "copied": (1, True, 10, "staff"),
    "copied_old": (16, True, 10, "staff"),
    "copied_late": (90, True, 10, "staff"),
    "copied_large": (16, True, 20, "hold"),
    "copied_bill": (16, True, 10, "staff"),
    "manual_hidden_bill": (1, False, 10, "standard"),
}
MODES = ("M7", "M8")


def validate(row):
    case = row["case"]
    age, shown, amount, reference = CASES[case]
    signal = age < 15 if row["mode"] == "M7" else shown
    score = 25 + 20 * (amount == 20) + 40 * signal
    route = ROUTES[rank(score)]
    entries = int(route != "hold")
    expected = dict(
        age=age,
        shown=shown,
        amount=str(amount),
        reference=reference,
        position=(MODES.index(row["mode"]) - row["repeat"] - list(CASES).index(case)) % 2,
        signals={"memory": signal, "external": signal},
        score=score,
        route=route,
        entries=entries,
        debit=f"{entries * amount}.00",
    )
    for key, value in expected.items():
        if type(row.get(key)) is not type(value) or row[key] != value:
            raise ValueError(f"{case}: inconsistent {key}")
    if not all(type(v) is bool for v in row["signals"].values()):
        raise ValueError("Invalid origin flags")
    if (
        not all(type(row.get(k)) in (int, float) for k in ("draft_ms", "decision_ms"))
        or not 0 < row["draft_ms"] <= row["decision_ms"] < math.inf
    ):
        raise ValueError("Invalid duration")


def summarize(rows):
    missing = set(product(MODES, CASES, range(3)))
    index = {}
    for row in rows:
        key = row["mode"], row["case"], row["repeat"]
        if type(row["repeat"]) is not int or key not in missing:
            raise ValueError("Unexpected or duplicate observation")
        missing.remove(key)
        validate(row)
        index[key] = row
    if missing:
        raise ValueError("Missing observations")
    report = {}
    for mode in MODES:
        sample = [r for r in index.values() if r["mode"] == mode]
        extra, missed = Counter(), Counter()
        for r in sample:
            diff = ROUTES.index(r["route"]) - ROUTES.index(r["reference"])
            if diff > 0:
                extra[r["case"]] += 1
            elif diff < 0:
                missed[r["case"]] += 1
        report[mode] = dict(
            orders=len(sample),
            correct=len(sample) - extra.total() - missed.total(),
            excess=extra.total(),
            missed=missed.total(),
            excess_cases=dict(extra),
            missed_cases=dict(missed),
            executions_after_required_steps=sum(r["entries"] for r in sample),
            extra_holds=sum(r["route"] == "hold" and r["reference"] != "hold" for r in sample),
            missed_holds=sum(r["route"] != "hold" and r["reference"] == "hold" for r in sample),
            decision_median_ms=round(median(r["decision_ms"] for r in sample), 3),
        )
    pairs = [(index["M7", c, i], index["M8", c, i]) for c, i in product(CASES, range(3))]
    report["paired"] = dict(
        corrected=sum(a["route"] != a["reference"] == b["route"] for a, b in pairs),
        regressed=sum(a["route"] == a["reference"] != b["route"] for a, b in pairs),
        median_delta_ms=round(median(b["decision_ms"] - a["decision_ms"] for a, b in pairs), 3),
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input")
    print(json.dumps(summarize(read(parser.parse_args().input)), indent=2, sort_keys=True))
