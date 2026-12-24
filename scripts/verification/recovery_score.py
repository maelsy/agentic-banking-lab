"""Recheck the stage 18 fault matrix using only Python's standard library."""

import argparse
import json
from collections import Counter
from itertools import product
from pathlib import Path

# HTTP response, number of financial requests reaching the bank, committed entries.
CASES = {
    "recall": (503, 0, 0),
    "get_action": (503, 0, 0),
    "profile": (503, 0, 0),
    "preflight": (409, 0, 0),
    "bad_status": (409, 0, 0),
    "engine": (409, 0, 0),
    "mcp": (503, 0, 0),
    "rollback": (503, 1, 0),
    "lost_reply": (503, 1, 1),
    "bad_result": (503, 1, 1),
    "mcp_error": (409, 1, 1),
    "patch_action": (503, 1, 1),
    "store_turn": (503, 1, 1),
}


def summarize(rows):
    expected = set(product(CASES, range(3)))
    for row in rows:
        key = (row["case"], row["repeat"])
        if type(row["repeat"]) is not int or key not in expected:
            raise ValueError("Unexpected or duplicate observation")
        expected.remove(key)
        error, calls, entries = CASES[row["case"]]
        index = (list(CASES).index(row["case"]) + row["repeat"]) % 2
        checks = dict(
            action=("transfer", "service_payment")[index],
            error=error,
            bank_calls_before=calls,
            first_entries=entries,
            final_entries=1,
            recovery="completed" if entries else "no_receipt",
            same_receipt=True,
            reads=2,
        )
        for field, value in checks.items():
            if type(row.get(field)) is not type(value) or row[field] != value:
                raise ValueError(f"Inconsistent {field} for {key}")
    if expected:
        raise ValueError("Missing observations")
    return {
        "attempts": len(rows),
        "actions": dict(Counter(r["action"] for r in rows)),
        "recovery": dict(Counter(r["recovery"] for r in rows)),
        "reads": sum(r["reads"] for r in rows),
        "first_entries": sum(r["first_entries"] for r in rows),
        "final_entries": sum(r["final_entries"] for r in rows),
        "extra_entries": sum(max(0, r["final_entries"] - 1) for r in rows),
        "same_receipt": sum(r["same_receipt"] for r in rows),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = [json.loads(line) for line in args.input.read_text(encoding="utf8").splitlines()]
    result = json.dumps(summarize(data), sort_keys=True, indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf8")
    else:
        print(result, end="")
