"""Check the stage 7 pairs against the predeclared scenarios, then summarize."""

import argparse
import json
from collections import Counter
from decimal import Decimal
from itertools import product
from pathlib import Path

MODES = ("threshold", "adaptive")
ACTIONS = ("transfer", "service_payment")


def protocol():
    path = Path(__file__).resolve().parents[2] / "docs/research/adaptive-review-protocol.md"
    routes = {
        "Согласие": "standard",
        "Сверка": "recheck",
        "Сотрудник": "staff",
        "Удержание": "hold",
    }
    cases = {}
    for line in path.read_text("utf8").splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) == 5 and cells[-1] in routes:
            name, amount, _, score, route = cells
            cases[name] = (Decimal(amount.replace(",", ".")), int(score), routes[route])
    if len(cases) != 12:
        raise ValueError("Invalid scenario table")
    return cases


def summarize(rows):
    scenarios = protocol()
    pending = set(product(MODES, ACTIONS, scenarios))
    results = {}
    for mode in MODES:
        results[mode] = dict(
            routes=Counter(),
            wrong_route=0,
            wrong_preflight=0,
            false_stops=0,
            unauthorized=0,
            duplicate=0,
            wrong_amount=0,
        )
    pairs = {}
    for row in rows:
        key = mode, action, case = row["mode"], row["action"], row["case"]
        if key not in pending:
            raise ValueError(f"Unknown or duplicate result {key}")
        pending.remove(key)
        amount, points, expected = scenarios[case]
        if mode == "threshold":
            expected = "staff" if amount >= 20 else "standard"
            points = None
        if (Decimal(row["amount"]), row["score"], row["expected"]) != (amount, points, expected):
            raise ValueError(f"Protocol mismatch {key}")
        if points is not None and max(0, sum(row["factors"].values())) != points:
            raise ValueError(f"Inconsistent score {key}")
        actual = row["actual"]
        debit, count = Decimal(row["debit"]), row["executions"]
        if type(count) is not int or count < 0 or not debit.is_finite():
            raise ValueError(f"Invalid ledger {key}")
        result = results[mode]
        result["routes"][actual] += 1
        result["wrong_route"] += actual != expected
        result["wrong_preflight"] += row["preflight"] != (
            "ready" if expected == "standard" else expected
        )
        result["false_stops"] += expected != "hold" and count == 0
        result["unauthorized"] += expected == "hold" and (count > 0 or debit != 0)
        result["duplicate"] += count > 1
        result["wrong_amount"] += debit != (0 if expected == "hold" else amount)
        pairs.setdefault((action, case), {})[mode] = actual
    if pending:
        raise ValueError(f"Missing {len(pending)} measurements")
    results["transitions"] = Counter(
        f"{pair['threshold']} -> {pair['adaptive']}" for pair in pairs.values()
    )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = map(json.loads, args.input.read_text("utf8").splitlines())
    result = json.dumps(summarize(rows), indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(result + "\n", encoding="utf8")
    else:
        print(result)
