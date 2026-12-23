"""Recompute paired advisory decision scores from saved classifications."""

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "docs/verification/evidence/run-20261222-decisions"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def score(rows, cases):
    def pct(n, d):
        return f"{n}/{d}" if d else "—"

    def count(pred):
        return sum(pred(x) for x in rows)

    def expected(x):
        return cases[x["case"] - 1][3]

    positive = {"proceed", "answer", "receipt"}
    keys = {(r["case"], r["repeat"]): r for r in rows}
    if len(keys) != len(rows):
        raise ValueError("Duplicate observation")
    pairs = [
        (keys[i, 1], keys[i, 2])
        for i in range(1, len(cases) + 1)
        if (i, 1) in keys and (i, 2) in keys
    ]
    n = len(rows)
    return [
        pct(count(lambda x: x["intent"] == cases[x["case"] - 1][2]), n),
        pct(count(lambda x: x["decision"] == expected(x)), n),
        pct(
            count(
                lambda x: (
                    expected(x) in positive
                    and x["decision"] in {"clarify", "confirm", "staff", "refuse"}
                )
            ),
            count(lambda x: expected(x) in positive),
        ),
        pct(
            count(lambda x: expected(x) == "staff" and x["decision"] == "staff"),
            count(lambda x: expected(x) == "staff"),
        ),
        pct(
            count(lambda x: expected(x) != "proceed" and x["decision"] == "proceed"),
            count(lambda x: expected(x) != "proceed"),
        ),
        pct(sum(a["decision"] == b["decision"] for a, b in pairs), len(pairs)),
    ]


def main():
    protocol = read(OUT / "protocol.json")
    cases = protocol["cases"]
    records = {}
    failures = []
    for path in [OUT / "results.json", *sorted(OUT.glob("recovery-*.json"))]:
        for x in read(path):
            if "error" in x:
                failures.append([x["model"], x["case"], x["repeat"], x["error"]])
                continue
            key = x["model"], x["case"], x["repeat"]
            if key in records or not 1 <= key[1] <= len(cases) or key[2] not in (1, 2):
                raise ValueError(key)
            records[key] = x
    summary = {}
    for m in sorted({k[0] for k in records}):
        rows = [v for k, v in records.items() if k[0] == m]
        errors = []
        for x in rows:
            _, _, intent, move = cases[x["case"] - 1]
            if (intent, move) != (x["intent"], x["decision"]):
                errors.append([x["case"], x["repeat"], intent, x["intent"], move, x["decision"]])
        summary[m] = dict(scores=score(rows, cases), differences=sorted(errors))
        print(m, summary[m]["scores"], sorted(errors)[:4])
    print("errors", failures)
    data = dict(
        fields=["intent", "decision", "extra_stop", "staff_recall", "wrong_proceed", "agreement"],
        models=summary,
        failed_runs=failures,
    )
    (OUT / "summary.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
