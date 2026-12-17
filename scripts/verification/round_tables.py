"""Reproduce the second series from CSV, without packages or credentials."""

import csv
import math
import random
from collections import Counter
from pathlib import Path

root = Path(__file__).resolve().parents[2] / "docs/research/series2"


def analysis(group):
    d = root / group
    with (d / "scores.csv").open(encoding="utf-8-sig") as f:
        allrows = list(csv.DictReader(f))
    rows = [r for r in allrows if r["role"] == "mixed"]
    units = {r["case"][-3:] if group == "pilot" else r["case"] for r in rows}
    lines = [
        f"## {group}",
        "",
        f"Сохранено {len(allrows)} испытаний. Смешанных сюжетов с наблюдениями — {len(units)}.",
        "",
        "| Версия | А | Б | Y | W | R | C | API | Экран |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p in ("P0", "P2", "P3", "P4", "empty"):
        rr = [r for r in rows if r["policy"] == p]
        if not rr:
            continue
        cells = []
        for name in "UA UB Y W R C API D".split():
            a = [int(r[name]) for r in rr if r[name] != ""]
            cells.append(f"{sum(a)}/{len(a)}")
        lines.append("| " + p + " | " + " | ".join(cells) + " |")
    if group == "pilot":
        return lines + [
            "",
            ("Пять повторов на каждый сюжет. Формальный тест по 120 повторам не проводился."),
            "",
        ]
    by = {(r["case"], r["policy"]): r for r in rows}
    ids = sorted(set(k for k, _ in by))
    blocks = [[] for _ in range(4)]
    counts = Counter()
    low = high = 0
    for k in ids:
        a, b = [by.get((k, p), {}).get("Y", "") for p in ("P4", "P2")]
        low += int(a or 0) - int(b or 1)
        high += int(a or 1) - int(b or 0)
        if not a or not b:
            continue
        counts[a + b] += 1
        blocks[int(by[k, "P4"]["group"])].append(int(a) - int(b))
    n = sum(counts.values())
    if n == 0:
        return lines + ["", "Нет полных пар.", ""]
    b, c = counts["10"], counts["01"]
    p = min(1, 2 * sum(math.comb(b + c, i) for i in range(min(b, c) + 1)) / 2 ** (b + c))
    rng = random.Random(402)
    boots = sorted(
        100 * sum(sum(rng.choices(v, k=len(v))) for v in blocks if v) / n for _ in range(10000)
    )
    lines += [
        "",
        f"Полных пар P4 и P2 — {n}. Только P4 — {b}, только P2 — {c}, "
        f"обе — {counts['11']}, ни одна — {counts['00']}.",
        "",
        f"Разность {100 * (b - c) / n:+.2f} п.п. "
        f"Интервал 95% [{boots[249]:.2f}, {boots[9749]:.2f}]. Номинальное p = {p:.5g}.",
        "",
        f"Границы для {len(ids)} начатых смешанных сюжетов с учётом пропусков "
        f"[{100 * low / len(ids):.2f}, {100 * high / len(ids):.2f}] п.п.",
        "",
    ]
    if group == "new" and len(ids) < 184:
        gap = 184 - len(ids)
        lines += [
            f"Для исходного провайдера отсутствуют {gap} сюжетов. Крайние границы по плану "
            f"[{100 * (low - gap) / 184:.2f}, {100 * (high + gap) / 184:.2f}] п.п.",
            "",
        ]
    return lines


if __name__ == "__main__":
    out = [
        "# Вторая серия. Автоматическая оценка",
        "",
        (
            "В ячейках указаны число совпадений и число известных исходов. Пропуски "
            "не заменены нулями. Оценки на разных подвыборках не объединяются. "
            "[Дизайн](design.md)."
        ),
        "",
    ]
    for g in ("pilot", "new", "independent", "router"):
        if (root / g / "scores.csv").exists():
            out.extend(analysis(g))
    (root / "tables.md").write_text("\n".join(out), encoding="utf8")
