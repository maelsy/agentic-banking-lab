"""Validate coverage and compare paired, offline bank outcomes."""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs/verification/evidence"
SOURCE = EVIDENCE / "run-20261222-decisions"
OUT = EVIDENCE / "run-20261222-replay"
STAGE5 = EVIDENCE / "run-20261222-preflight"


def score(rows):
    reference = {}
    for name in ("results.json", "recovery-deepseek-v4.1-flash.json"):
        for x in json.loads((SOURCE / name).read_text("utf8")):
            if "decision" in x:
                reference[x["model"], x["case"], x["repeat"]] = x
    pairs = defaultdict(dict)
    for row in rows:
        key = row["model"], row["case"], row["repeat"]
        mode = row["gate"]
        if type(mode) is not bool or mode in pairs[key]:
            raise ValueError(f"Invalid or duplicate mode for {key}")
        if key in reference and any(row[k] != v for k, v in reference[key].items()):
            raise ValueError(f"Changed source for {key}")
        pairs[key][mode] = row
    control = ("control", 0, 1)
    if len(reference) != 180 or set(pairs) != set(reference) | {control}:
        raise ValueError("Unexpected coverage")
    if any(len(pair) != 2 for pair in pairs.values()):
        raise ValueError("Missing mode")
    controls = pairs.pop(control)
    summary = {"control": [controls[b]["outcome"] for b in (False, True)]}
    for gate in (False, True):
        subset = [pair[gate] for pair in pairs.values()]
        summary["enabled" if gate else "disabled"] = {
            "outcomes": dict(Counter(x["outcome"] for x in subset)),
            "financial_checks": dict(Counter(d for x in subset for d in x["financial"])),
            "denied": sum(len(x["denied"]) for x in subset),
        }
    summary["changed_outcomes"] = [
        key for key, pair in pairs.items() if pair[True]["outcome"] != pair[False]["outcome"]
    ]
    return summary


def compare(rows, baseline):
    previous = score(baseline)
    current = score(rows)
    if current["disabled"] != previous["disabled"]:
        raise ValueError("Baseline changed")

    def key(x):
        return x["model"], x["case"], x["repeat"], x["gate"]

    old = {key(x): x for x in baseline}
    transitions = Counter()
    statuses = Counter()
    for row in rows:
        before = old[key(row)]
        if row["model"] == "control":
            continue
        if row["gate"]:
            statuses.update(row["bank_checks"])
        if before["outcome"] != row["outcome"]:
            if not row["gate"] or not before["outcome"].endswith("_bank_denied"):
                raise ValueError(key(row))
            if row["outcome"] != before["outcome"].replace("_bank_denied", "_preflight_denied"):
                raise ValueError(key(row))
            if row["financial"] != ["deny"] or row["tools"] != before["tools"][:-1]:
                raise ValueError(key(row))
            transitions[row["outcome"]] += 1
        elif before["tools"] != row["tools"]:
            raise ValueError(key(row))
    current["earlier_denials"] = dict(transitions)
    current["bank_checks"] = dict(statuses)
    current["previous_enabled"] = previous["enabled"]
    return current


if __name__ == "__main__":
    raw = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT / "pairs.jsonl"
    rows = [json.loads(line) for line in raw.read_text("utf8").splitlines()]
    destination = OUT
    if any("bank_checks" in row for row in rows):
        baseline = [
            json.loads(line) for line in (OUT / "pairs.jsonl").read_text("utf8").splitlines()
        ]
        summary = compare(rows, baseline)
        destination = STAGE5
    else:
        summary = score(rows)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "pairs.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf8"
    )
    (destination / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf8")
    print({k: v for k, v in summary.items() if k != "changed_outcomes"})
