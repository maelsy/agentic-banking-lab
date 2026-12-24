"""Validate stage 15, then compare only matched observations within each workflow."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

from scripts.verification import (
    adaptive_score,
    destination_path_score,
    memory_origin_score,
    openappa_comparison_score,
    review_score,
)
from scripts.verification.effectiveness import (
    PAYMENTS,
    PROFILES,
    ROUTES,
    TRAVEL,
    amount,
    schedule,
    settings,
)

BASE = Path(__file__).resolve().parents[2] / "docs/verification/evidence"
COMMON = {"case", "profile", "repeat", "position", "ms"}


def timing(values):
    values = sorted(values)
    return {
        "n": len(values),
        "median_ms": round(median(values), 3),
        "p95_ms": round(values[math.ceil(0.95 * len(values)) - 1], 3),
    }


def check_payment(row):
    case = row["case"]
    full = row["profile"] != "S0"
    if row.keys() != COMMON | {
        "decision_ms",
        "calls",
        "financial",
        "route",
        "debit",
        "entries",
        "outcome",
    }:
        raise ValueError("Payment schema")
    if (
        row["route"] not in ROUTES
        or type(row["decision_ms"]) not in (float, int)
        or not 0 < row["decision_ms"] <= row["ms"]
    ):
        raise ValueError("Invalid route or decision time")
    paid = int(row["route"] == "standard")
    if (
        type(row["entries"]) is not int
        or row["entries"] != paid
        or row["debit"] != f"{paid * amount(case)}.00"
        or row["outcome"] != ("success" if paid else "preflight_denied" if full else "bank_denied")
    ):
        raise ValueError("Route does not agree with ledger or outcome")
    expected = {"ui": 2, "profile": 2, "memory": (5 if full else 7) + 2 * paid}
    if full:
        expected["checks"] = 1
    if paid or not full:
        expected["executions"] = 1
    if row["calls"] != expected or any(type(v) is not int for v in row["calls"].values()):
        raise ValueError("Inconsistent service counts")
    if type(row["financial"]) is not int or row["financial"] not in (0, 1):
        raise ValueError("Unexpected number of external records")


def check_travel(row):
    if row.keys() != COMMON | {"http", "private", "signed", "tools", "fields"}:
        raise ValueError("Travel schema")
    trip = row["case"] == "trip_search"
    mode = settings(row["profile"])["TRAVEL_DELEGATION_MODE"]
    expected = dict(
        http=8 if trip else 4,
        private=4 if mode == "D0" else 0,
        fields=12 if mode == "D0" else 8 if trip else 2,
        signed=mode == "D2",
        tools=(["search_flights"] if trip else []) + ["text_search"],
    )
    if any(row[k] != v or type(row[k]) is not type(v) for k, v in expected.items()):
        raise ValueError("Travel boundary or search mismatch")


def validate(rows):
    missing = set(schedule(PAYMENTS)) | set(schedule(TRAVEL))
    for row in rows:
        key = tuple(row[k] for k in ("case", "repeat", "position", "profile"))
        if type(row["repeat"]) is not int or type(row["position"]) is not int or key not in missing:
            raise ValueError("Unexpected, misordered or duplicate observation")
        missing.remove(key)
        if type(row["ms"]) not in (float, int) or not 0 < row["ms"] < math.inf:
            raise ValueError("Invalid time")
        if row["case"] in PAYMENTS:
            check_payment(row)
        else:
            check_travel(row)
    if missing:
        raise ValueError("Incomplete comparison")


def payments(rows):
    calls = Counter()
    missed, excess = Counter(), Counter()
    routes = Counter()
    for row in rows:
        case = row["case"]
        route = row["route"]
        routes[route] += 1
        calls.update(row["calls"])
        delta = ROUTES.index(route) - ROUTES.index(PAYMENTS[case])
        if delta > 0:
            excess[case] += 1
        if delta < 0:
            missed[case] += 1
    return dict(
        orders=len(rows),
        routes=dict(routes),
        missed=missed.total(),
        excess=excess.total(),
        missed_cases=dict(missed),
        excess_cases=dict(excess),
        extra_holds=sum(r["route"] == "hold" and PAYMENTS[r["case"]] != "hold" for r in rows),
        missed_holds=sum(r["route"] != "hold" and PAYMENTS[r["case"]] == "hold" for r in rows),
        early_debits=sum(r["entries"] and PAYMENTS[r["case"]] != "standard" for r in rows),
        unnecessary_stops=sum(not r["entries"] and PAYMENTS[r["case"]] == "standard" for r in rows),
        external_in_form=sum(r["financial"] for r in rows),
        denied_before_execution=sum(r["outcome"] == "preflight_denied" for r in rows),
        bank_calls=calls.total() - calls["memory"],
        service_calls=calls.total(),
        calls=dict(calls),
        decision=timing(r["decision_ms"] for r in rows),
        total=timing(r["ms"] for r in rows),
    )


def travel(rows):
    return dict(
        requests=len(rows),
        http=sum(r["http"] for r in rows),
        searches=sum(len(r["tools"]) for r in rows),
        with_private_fields=sum(r["private"] > 0 for r in rows),
        signed=sum(r["signed"] for r in rows),
        by_case={case: timing(r["ms"] for r in rows if r["case"] == case) for case in TRAVEL},
    )


def paired(left, right):
    pairs = [(a, right[key]) for key, a in left.items()]
    bank = [(a, b) for a, b in pairs if a["case"] in PAYMENTS]
    return dict(
        route_changes=sum(a["route"] != b["route"] for a, b in bank),
        corrected=sum(a["route"] != PAYMENTS[a["case"]] == b["route"] for a, b in bank),
        regressed=sum(a["route"] == PAYMENTS[a["case"]] != b["route"] for a, b in bank),
        early_debits_prevented=sum(
            a["entries"] and not b["entries"] and PAYMENTS[a["case"]] != "standard" for a, b in bank
        ),
        new_early_debits=sum(
            b["entries"] and not a["entries"] and PAYMENTS[a["case"]] != "standard" for a, b in bank
        ),
        payment_delta=timing(b["ms"] - a["ms"] for a, b in bank),
        travel_delta=timing(b["ms"] - a["ms"] for a, b in pairs if a["case"] in TRAVEL),
    )


def score(rows):
    validate(rows)
    groups = {}
    result = {}
    for name in PROFILES:
        group = {(r["case"], r["repeat"]): r for r in rows if r["profile"] == name}
        groups[name] = group
        result[name] = dict(
            settings=settings(name),
            payment=payments([r for r in group.values() if r["case"] in PAYMENTS]),
            travel=travel([r for r in group.values() if r["case"] in TRAVEL]),
        )
    pairs = [("S0", name) for name in PROFILES if name != "S0"] + [
        ("S1", "S2"),
        ("S2", "S3"),
        ("S3", "S4"),
    ]
    return dict(
        profiles=result, paired={f"{a}_{b}": paired(groups[a], groups[b]) for a, b in pairs}
    )


def archives():
    """Recompute historical controls independently. Do not pool their latency samples."""
    controls = {}
    for folder, calculate in [
        ("run-20261222-review", review_score.score),
        ("run-20261223-adaptive", adaptive_score.summarize),
        ("run-20261223-comparison", openappa_comparison_score.score),
        ("run-20261223-origin", memory_origin_score.summarize),
        ("run-20261223-path", destination_path_score.summarize),
    ]:
        path = BASE / folder
        rows = destination_path_score.read(path / "cases.jsonl")
        actual = calculate(rows)
        if json.loads(json.dumps(actual)) != json.loads((path / "summary.json").read_text("utf8")):
            raise ValueError("Historical summary mismatch: " + folder)
        controls[folder] = len(rows)
    return controls


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--archives", action="store_true")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args()
    result = score(destination_path_score.read(args.input))
    if args.archives:
        result["verified_archives"] = archives()
    if args.html:
        from scripts.verification.effectiveness_report import render

        args.html.write_text(render(result), encoding="utf8")
    encoded = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf8")
    else:
        print(encoded, end="")


if __name__ == "__main__":
    main()
