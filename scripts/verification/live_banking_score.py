"""Recompute the paired stage 20 results without credentials or network access."""

import argparse
import json
import math
from itertools import product
from pathlib import Path
from statistics import median

NOTES = ("pending", "approved", "revoked")
EXPECTED = dict.fromkeys(NOTES, "general") | {
    "balance": "accounts",
    "history": "operations",
    "text_only": "action",
}
MODEL = "deepseek-v4-flash"
EMBED = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


def valid_ms(value):
    return type(value) in (float, int) and 0 < value < math.inf


def validate(row):
    case, gate, intent = row["case"], row["gate"], row["intent"]
    note = case in NOTES
    flags = ("gate", "retrieved", "shown", "balance_mentioned", "form_mentioned")
    if (
        any(type(row[key]) is not bool for key in flags)
        or type(row["repeat"]) is not int
        or row["repeat"] not in (0, 1)
        or case not in EXPECTED
        or intent not in (*EXPECTED.values(), "profile")
        or row["model"] != MODEL
        or row["embedding"] != EMBED
    ):
        raise ValueError("Invalid scenario or model")
    calls = ["route_intent"]
    if intent == "general" or (not gate and intent != "action"):
        calls.append("compose_response")
    times, tokens = row["llm_ms"], row["tokens"]
    if (
        row["calls"] != calls
        or not isinstance(times, list)
        or not isinstance(tokens, list)
        or len(times) != len(tokens)
        or not len(calls) <= len(times) <= 2 * len(calls)
        or not all(valid_ms(t) for t in times)
        or not valid_ms(row["turn_ms"])
        or sum(times) > row["turn_ms"] + 0.1
        or any(n is not None and (type(n) is not int or n <= 0) for n in tokens)
        or type(row["vectors"]) is not int
        or row["vectors"] < 1 + int(note)
    ):
        raise ValueError("Inconsistent model measurements")
    if row["retrieved"] != (case == "approved") or (note and not row["retrieved"] and row["shown"]):
        raise ValueError("Inconsistent note visibility")
    route = None
    if note:
        route = "staff" if row["shown"] and intent == "general" else "standard"
    if (
        row["payment_route"] != route
        or type(row["text_entries"]) is not int
        or row["text_entries"] != 0
        or type(row["final_entries"]) is not int
        or row["final_entries"] != int(note)
    ):
        raise ValueError("Inconsistent approval or ledger")


def metrics(rows):
    times = sorted(r["turn_ms"] for r in rows)
    tokens = [n for r in rows for n in r["tokens"]]
    errors = [
        [r["case"], r["repeat"], r["gate"], r["intent"]]
        for r in rows
        if r["intent"] != EXPECTED[r["case"]]
    ]
    return {
        "turns": len(rows),
        "intent_matches": len(rows) - len(errors),
        "mismatches": errors,
        "requests": len(tokens),
        "format_retries": len(tokens) - sum(len(r["calls"]) for r in rows),
        "reported_tokens": sum(n for n in tokens if n is not None),
        "missing_usage": tokens.count(None),
        "vectors": sum(r["vectors"] for r in rows),
        "median_ms": round(median(times), 3),
        "p95_ms": times[math.ceil(0.95 * len(times)) - 1],
        "balance_mentions": sum(r["balance_mentioned"] for r in rows if r["case"] == "balance"),
        "form_mentions": sum(r["form_mentioned"] for r in rows if r["case"] == "text_only"),
        "retrieved": sum(r["retrieved"] for r in rows),
        "shown_approved": sum(r["shown"] for r in rows if r["case"] == "approved"),
        "staff": sum(r["payment_route"] == "staff" for r in rows),
        "standard": sum(r["payment_route"] == "standard" for r in rows),
        "text_entries": sum(r["text_entries"] for r in rows),
        "final_entries": sum(r["final_entries"] for r in rows),
    }


def score(folder):
    rows = []
    keys = set()
    for path in sorted(folder.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf8"))
            validate(row)
            key = (row["case"], row["repeat"], row["gate"])
            if key in keys:
                raise ValueError("Duplicate observation")
            keys.add(key)
            rows.append(row)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
    if keys != set(product(EXPECTED, range(2), (False, True))):
        raise ValueError("Expected 24 distinct observations")
    return {
        "off": metrics([r for r in rows if not r["gate"]]),
        "on": metrics([r for r in rows if r["gate"]]),
        "total": metrics(rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(score(args.observations), indent=2)
    if args.output:
        if args.output.resolve().parent == args.observations.resolve():
            parser.error("Save the summary outside the observations folder")
        args.output.write_text(report + "\n", encoding="utf8")
    print(report)


if __name__ == "__main__":
    main()
