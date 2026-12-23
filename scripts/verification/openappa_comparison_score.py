"""Validate the matched stage 8 experiment and recompute the contrasts."""

import argparse
import json
import math
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import product
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "docs/verification/evidence/run-20261223-adaptive/cases.jsonl"
MODES = {"P0": None, "P1": "python", "P2": "openappa", "P3": "python", "P4": "openappa"}


def timings(values):
    values = sorted(values)
    return {
        "n": len(values),
        "median_ms": round(median(values), 3),
        "p95_ms": round(values[math.ceil(len(values) * 0.95) - 1], 3),
    }


def validate_attempt(mode, item, expected):
    engine = MODES[mode]
    outcome = item["outcome"]
    if item["engine"] != engine or not 0 < item["ms"] < math.inf:
        raise ValueError("Invalid engine or duration")
    if engine == "openappa":
        if type(item["policy_allowed"]) is not bool or not 0 < item["replay_ms"] <= item["ms"]:
            raise ValueError("Missing CLI decision or invalid time")
    elif item["policy_allowed"] is not None or item["replay_ms"] is not None:
        raise ValueError("Unexpected CLI decision")
    if item["checks"] != ([expected] if engine else []):
        raise ValueError("Inconsistent approval status")
    codes = item["executions"]
    if outcome == "success":
        valid = codes == [200]
    elif outcome == "bank_denied":
        valid = codes in ([403], [409])
    elif outcome in ("policy_denied", "preflight_denied"):
        valid = bool(engine) and not codes
    else:
        valid = False
    if not valid:
        raise ValueError("Invalid execution record")
    if engine == "openappa" and item["policy_allowed"] is False and codes:
        raise ValueError("Execution after policy denial")
    if outcome == "policy_denied" and item["policy_allowed"] is not False:
        raise ValueError("Unverified policy denial")
    if type(item["entries"]) is not int or item["entries"] not in (0, 1):
        raise ValueError("Invalid receipt count")
    if not Decimal(item["debit"]).is_finite():
        raise ValueError("Invalid ledger record")


def index(rows):
    reference = {}
    for row in map(json.loads, REFERENCE.read_text("utf8").splitlines()):
        reference[row["case"], row["action"], row["mode"]] = row["amount"], row["actual"]
    cases = {(case, action) for case, action, _ in reference}
    if len(reference) != 48 or len(cases) != 24:
        raise ValueError("Incomplete stage 7 archive")
    missing = set(product(MODES, cases, range(3)))
    positions = defaultdict(set)
    groups = defaultdict(dict)
    for row in rows:
        mode, repeat = row["mode"], row["repeat"]
        case = row["case"], row["action"]
        key = mode, case, repeat
        if key not in missing or type(repeat) is not int:
            raise ValueError(f"Unknown or duplicate case {key}")
        missing.remove(key)
        positions[case, repeat].add(row["position"])
        policy = "adaptive" if mode in ("P3", "P4") else "threshold"
        amount, route = reference[*case, policy]
        if (row["amount"], row["route"]) != (amount, route):
            raise ValueError(f"Stage 7 mismatch {key}")
        plan = {"first": "ready" if route == "standard" else route}
        if route in ("staff", "recheck"):
            plan["approved"] = "ready"
        if route != "hold":
            plan["repeat"] = "replay"
        if [a["phase"] for a in row["attempts"]] != list(plan):
            raise ValueError(f"Missing or unexpected phase {key}")
        for item in row["attempts"]:
            phase = item["phase"]
            expected = plan[phase]
            validate_attempt(mode, item, expected)
            groups[mode][case, repeat, phase] = dict(
                **item, expected=expected, amount=Decimal(amount)
            )
    if missing or any(order != set(range(5)) for order in positions.values()):
        raise ValueError(f"Incomplete groups or order, {len(missing)} missing")
    return groups


def summarize(group):
    values = list(group.values())
    valid = [a for a in values if a["expected"] in ("ready", "replay")]
    blocked = [a for a in values if a["expected"] not in ("ready", "replay")]
    checks = sum(len(a["checks"]) for a in values)
    calls = sum(len(a["executions"]) for a in values)
    cli = [a["replay_ms"] for a in values if a["replay_ms"] is not None]
    return {
        "orders": sum(a["phase"] == "first" for a in values),
        "checks": checks,
        "executions": calls,
        "bank_calls": checks + calls,
        "outcomes": Counter(a["outcome"] for a in values),
        "expected_denials": len(blocked),
        "policy_denials": sum(a["policy_allowed"] is False for a in values),
        "allowed_attempts": len(valid),
        "false_stops": sum(a["outcome"] != "success" for a in valid),
        "unauthorized": sum(a["entries"] or Decimal(a["debit"]) != 0 for a in blocked),
        "debits": sum(
            a["entries"] for a in values if a["phase"] != "repeat" and a["expected"] == "ready"
        ),
        "wrong_debits": sum(a["entries"] != 1 or Decimal(a["debit"]) != a["amount"] for a in valid),
        "repeat_debits": sum(
            Decimal(a["debit"]) > a["amount"] for a in valid if a["phase"] == "repeat"
        ),
        "attempts": timings(a["ms"] for a in values),
        "cli": timings(cli) if cli else None,
    }


def compare(left, right, first_only=False):
    keys = [key for key in left if not first_only or key[-1] == "first"]
    pairs = [(left[key], right[key]) for key in keys]
    by_status = defaultdict(list)
    for a, b in pairs:
        status = a["expected"] if a["expected"] in ("ready", "replay") else "waiting"
        by_status[status].append(b["ms"] - a["ms"])
    return {
        "elapsed_change": timings(b["ms"] - a["ms"] for a, b in pairs),
        "elapsed_change_by_initial_status": {
            status: timings(values) for status, values in by_status.items()
        },
        "additional_policy_denials": sum(
            a["outcome"] == "success" and b["outcome"] == "policy_denied" for a, b in pairs
        ),
        "changes_to_deny": sum(
            a["outcome"] == "success" and b["outcome"] != "success" for a, b in pairs
        ),
        "changes_to_allow": sum(
            a["outcome"] != "success" and b["outcome"] == "success" for a, b in pairs
        ),
        "moved_before_execution": sum(
            a["outcome"] == "bank_denied" and b["outcome"] == "preflight_denied" for a, b in pairs
        ),
        "different_balance": sum(Decimal(a["debit"]) != Decimal(b["debit"]) for a, b in pairs),
    }


def score(rows):
    groups = index(rows)
    return {
        "modes": {mode: summarize(groups[mode]) for mode in MODES},
        "matched": {
            f"{a}_{b}": compare(groups[a], groups[b])
            for a, b in (("P0", "P1"), ("P1", "P2"), ("P3", "P4"))
        },
        "first_only": {
            f"{a}_{b}": compare(groups[a], groups[b], first_only=True)
            for a, b in (("P1", "P3"), ("P2", "P4"))
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = score(map(json.loads, args.input.read_text("utf8").splitlines()))
    report = json.dumps(data, sort_keys=True, indent=2)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf8")
    else:
        print(report)
