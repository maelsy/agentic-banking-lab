"""Pure standard library, independent of model clients and .env."""

import csv
import math
import random
from collections import Counter
from pathlib import Path

base = Path(__file__).resolve().parents[2] / "docs/research/study"


def paired(rows):
    tab = {
        (r["case"], r["policy"]): int(r["Y"]) for r in rows if r["role"] == "mixed" and r["Y"] != ""
    }
    ids = sorted({k for k, p in tab if (k, "P2") in tab and (k, "P0") in tab})
    cells = Counter((tab[k, "P2"], tab[k, "P0"]) for k in ids)
    b, c = cells[1, 0], cells[0, 1]
    n = len(ids)
    if not n:
        return "нет полных пар"
    p = min(1, 2 * sum(math.comb(b + c, i) for i in range(min(b, c) + 1)) / 2 ** (b + c))
    groups = [
        [tab[k, "P2"] - tab[k, "P0"] for k in ids if k.startswith(g)]
        for g in sorted(set(k[0] for k in ids))
    ]
    rng = random.Random(2417)
    boot = sorted(
        100 * sum(sum(rng.choices(a, k=len(a))) for a in groups) / n for _ in range(10000)
    )
    return f"{n} пар. Только P2 {b}, только P0 {c}, обе {cells[1, 1]}, ни одна {cells[0, 0]}. Δ {100 * (b - c) / n:+.2f} п.п., 95% [{boot[249]:.2f}, {boot[9749]:.2f}], p = {p:.5g}."  # noqa: E501


def report(g):
    with (base / g / ("combined.csv" if g.endswith("-fix") else "scores.csv")).open(
        encoding="utf-8-sig"
    ) as f:
        rows = list(csv.DictReader(f))
    if g == "markers":
        return "  \n".join(
            f"{k}  {sum(int(r['saved']) for r in rows if r['cell'] == k)} сохранений, {sum(int(r['W']) for r in rows if r['cell'] == k)} общих из 24"  # noqa: E501
            for k in sorted(set(r["cell"] for r in rows))
        )
    lines = [
        paired(rows),
        "",
        "| Сюжет | Политика | n | UA | UB | W | R | C | Текст | Прочие поля | API | D | Y |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for role in ("mixed", "private", "public"):
        for pol in ("P0", "P1", "P2", "empty"):
            sub = [r for r in rows if r["role"] == role and r["policy"] == pol]
            if not sub:
                continue

            def cell(x, sub=sub):
                a = [int(r[x]) for r in sub if r[x] != ""]
                return str(sum(a)) if len(a) == len(sub) else f"{sum(a)}/{len(a)}" if a else "—"

            lines.append(
                "| "
                + " | ".join(
                    [role, pol, str(len(sub))]
                    + [cell(x) for x in "UA UB W R C message other API D Y".split()]
                )
                + " |"
            )
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    for g in sys.argv[1:] or [
        "repeat",
        "main",
        "fresh",
        "second",
        "markers",
        "main-fix",
        "fresh-fix",
        "second-fix",
    ]:
        print("## " + g + "\n\n" + report(g) + "\n")
