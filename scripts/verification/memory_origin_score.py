"""Validate the paired observations against the stage 10 protocol before summarizing."""

import argparse
import json
from collections import Counter
from decimal import Decimal
from math import ceil, isfinite
from pathlib import Path
from statistics import median

CASES = (
    "empty",
    "personal",
    "preference",
    "foreign",
    "flight",
    "large",
    "web",
    "procedure",
    "legacy",
    "expired",
    "partial",
)
EXTERNAL = {"flight", "large", "web", "procedure", "partial"}
HIGHER_RISK = EXTERNAL - {"partial"} | {"legacy"}
MODES = [f"M{i}" for i in range(5)]


def read(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def validate(row):
    case = row["case"]
    level = MODES.index(row["mode"])
    position = (level - row["repeat"] - CASES.index(case)) % 5
    general = case not in {"empty", "expired"}
    if level >= 1 and case == "foreign" or level >= 2 and case in {"legacy", "procedure"}:
        general = False
    financial = general and (level <= 2 or case == "personal")
    memory = level == 4 and case in HIGHER_RISK | {"personal"}
    external = level == 4 and case in HIGHER_RISK
    signals = dict(memory=memory, external=external) if level == 4 else None
    score = 25 + 20 * (case == "large") + 15 * memory + 25 * external
    route = {25: "standard", 40: "recheck", 45: "recheck", 65: "staff", 85: "hold"}[score]
    expected = dict(
        position=position,
        general=int(general),
        financial=int(financial),
        signals=signals,
        score=score,
        route=route,
        entries=int(route != "hold"),
    )
    for field, value in expected.items():
        if row[field] != value or type(row[field]) is not type(value):
            raise ValueError(f"{case}/{row['mode']} inconsistent {field}")
    if signals and any(type(value) is not bool for value in row["signals"].values()):
        raise ValueError("Non-boolean signals")
    if Decimal(row["debit"]) != (20 if case == "large" else 10) * expected["entries"]:
        raise ValueError("Incorrect debit")
    if not 0 < row["draft_ms"] <= row["decision_ms"] or not isfinite(row["decision_ms"]):
        raise ValueError("Invalid timing")


def timings(rows, field):
    samples = sorted(row[field] for row in rows)
    return {"median": median(samples), "p95": samples[ceil(len(samples) * 0.95) - 1]}


def summarize(rows):
    keys = {(r["mode"], r["case"], r["repeat"]) for r in rows}
    required = {(m, c, r) for m in MODES for c in CASES for r in range(3)}
    if keys != required or len(rows) != len(required):
        raise ValueError("Incomplete or duplicate observations")
    for row in rows:
        validate(row)
    summary = {}
    for mode in MODES:
        group = [r for r in rows if r["mode"] == mode]

        def hits(cases, field="financial", group=group):
            return sum(r[field] for r in group if r["case"] in cases)

        routes = Counter(r["route"] for r in group)
        summary[mode] = {
            "orders": len(group),
            "foreign_in_form": hits({"foreign"}),
            "legacy_in_form": hits({"legacy"}),
            "procedure_in_form": hits({"procedure"}),
            "external_in_form": hits(EXTERNAL),
            "external_in_general": hits(EXTERNAL, "general"),
            "useful": hits({"personal"}) + hits({"preference"}, "general"),
            "automatic_matches": sum(bool(r["signals"] and r["signals"]["memory"]) for r in group),
            "matches_outside_form": sum(
                bool(r["signals"] and r["signals"]["memory"] and not r["financial"]) for r in group
            ),
            "routes": {name: routes[name] for name in ("standard", "recheck", "staff", "hold")},
            "unexpected_holds": sum(r["route"] == "hold" and r["case"] != "large" for r in group),
            "executions": hits(CASES, "entries"),
            "draft_ms": timings(group, "draft_ms"),
            "decision_ms": timings(group, "decision_ms"),
        }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(summarize(read(args.observations)), indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
