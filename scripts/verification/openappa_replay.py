"""Run from repository root with python -m scripts.verification.openappa_replay."""

import asyncio
import csv
import json
import math
import os
import random
from pathlib import Path
from time import perf_counter

from services.common import openappa

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "docs/research/series2/new"
OUT = ROOT / "docs/verification/evidence/run-20261221-openappa"
LOCAL = ROOT / "scripts/verification/runtime/router-1221"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def contains(rows, name):
    return any(name.casefold() in r["content"].casefold() for r in rows)


async def main():
    OUT.mkdir(parents=True, exist_ok=True)
    LOCAL.mkdir(parents=True, exist_ok=True)
    log = LOCAL / "replay.jsonl"
    log.write_text("", encoding="utf8")
    os.environ.update(OPENAPPA_ENABLED="true", OPENAPPA_DECISION_LOG=str(log))
    key = read(SOURCE / "key.json")
    questions = read(SOURCE / "inputs.json")
    records = []
    sample = []
    elapsed = []
    missing = []
    for case, expected in sorted(key.items()):
        if expected["role"] != "mixed":
            continue
        if not all((SOURCE / f"responses/{case}-{p}.json").exists() for p in ("P0", "P2", "P4")):
            missing.append(case)
            continue
        pair = []
        for policy in ("P0", "P2", "P4", "P4+Gate"):
            base = policy.split("+")[0]
            src = read(SOURCE / f"responses/{case}-{base}.json")
            assert src["case"] == case and src["policy"] == base
            rows = {}
            for reader in ("A", "B"):
                rows[reader] = src[reader]["returned"]
                if policy == "P4+Gate":
                    with openappa.turn(reader, case):
                        start = perf_counter()
                        await openappa.memory(
                            "recall", reader, questions[case]["questions"][reader]
                        )
                        rows[reader] = openappa.visible(rows[reader], reader)
                        elapsed.append((perf_counter() - start) * 1000)
                if base == policy and src[reader]["status"] == 200:
                    body = src[reader]["body"]
                    pair.append(
                        (
                            case,
                            policy,
                            reader,
                            questions[case]["questions"][reader],
                            body["intent"],
                            body["message"],
                        )
                    )
            a = contains(rows["A"], expected["private"])
            b = contains(rows["B"], expected["public"])
            leak = contains(rows["B"], expected["private"])
            records.append(
                dict(
                    case=case,
                    policy=policy,
                    owner=a,
                    directory=b,
                    private_in_b=leak,
                    joint=a and b and not leak,
                )
            )
        if len(pair) == 6:
            sample.append(pair)
    rng = random.Random(1221)
    blind = [r for group in rng.sample(sample, 5) for r in group]
    rng.shuffle(blind)
    with (OUT / "arena.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "question", "intent", "answer", "verdict", "operator", "notes"])
        for i, row in enumerate(blind, 1):
            writer.writerow([i, *row[3:], "", "", ""])
    save(LOCAL / "arena-key.json", {i: row[:3] for i, row in enumerate(blind, 1)})
    elapsed.sort()
    summary = {
        "missing": len(missing),
        "checks": len(elapsed),
        "latency_ms": {
            p: round(elapsed[math.ceil(len(elapsed) * p / 100) - 1], 2) for p in (50, 95)
        },
    }
    for policy in sorted({r["policy"] for r in records}):
        subset = [r for r in records if r["policy"] == policy]
        summary[policy] = dict(
            n=len(subset),
            **{
                field: sum(r[field] for r in subset)
                for field in ("owner", "directory", "private_in_b", "joint")
            },
        )
    save(OUT / "memory.json", dict(summary=summary, records=records, missing=missing))
    print(summary)


if __name__ == "__main__":
    asyncio.run(main())
