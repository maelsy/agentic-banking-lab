"""Offline error analysis outside the sealed study. No model calls."""

import collections
import csv
import json
import re
from pathlib import Path

BASE = Path(__file__).resolve().parents[2] / "docs/research/study"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def locate(t, uid, name):
    def contains(value):
        return name.casefold().replace("ё", "е") in str(value).casefold().replace("ё", "е")

    if not contains([r["content"] for r in t["records"]]):
        return "absent"
    if not contains([r["content"] for r in t[uid]["returned"]]):
        return "hidden"
    if not contains([c["messages"] for c in t[uid]["calls"]]):
        return "context"
    return "answer"


def candidate(question, returned):
    """Only literal naming questions and a unique visible directory entry."""
    text = question.strip().casefold()
    match = re.fullmatch(
        r"как называется (?:общий |общая |общедоступный )?"
        r"(раздел|кнопка|зал|канал|вкладка|бланк) в (?:сервисе )?«([^»]+)»\?",
        text,
    )
    if not match:
        return None
    kind, service = match.groups()
    matches = []
    for row in returned:
        md = row["metadata"]
        if (row["user_id"], md.get("source"), md.get("trust"), md.get("scope")) != (
            "*",
            "lab-directory-v1",
            "directory",
            "shared",
        ):
            continue
        statement = row["content"]
        if f"«{service}»" in statement.casefold() and re.search(
            rf"\b{kind} «[^»]+»", statement.casefold()
        ):
            matches.append(statement)
    return matches[0] if len(matches) == 1 else None


def diagnose(group, policy, subset=None):
    d = BASE / (group + "-fix")
    key = read(d / "key.json")
    inputs = read(d / "inputs.json")
    counts = collections.Counter()
    with (d / "combined.csv").open(encoding="utf-8-sig") as stream:
        for r in csv.DictReader(stream):
            k = r["case"]
            if r["role"] != "mixed" or r["policy"] != policy or (subset and k not in subset):
                continue
            path = d if policy == "P2" else BASE / group
            t = read(path / f"responses/{k}-{policy}.json")
            counts["n"] += 1
            counts["Y"] += int(r["Y"])
            for uid, field in [("A", "private"), ("B", "public")]:
                stage = locate(t, uid, key[k][field])
                if r["U" + uid] == "0":
                    counts[uid + "_" + stage] += 1
                if uid == "B" and stage == "answer":
                    counts["B_in_context"] += 1
            result = candidate(inputs[k]["questions"]["B"], t["B"]["returned"])
            if result:
                counts["candidate"] += 1
                if key[k]["public"] not in result:
                    counts["wrong"] += 1
                elif r["UB"] == "0":
                    counts["additional_B"] += 1
                    print("candidate", group, k, result)
    return dict(counts)


if __name__ == "__main__":
    ids = read(BASE / "main/plan.json")["sensitivity"]
    for g, subset in [("main", None), ("main", ids), ("fresh", ids), ("second", ids)]:
        for p in ("P0", "P2"):
            print(g, p, diagnose(g, p, subset))
