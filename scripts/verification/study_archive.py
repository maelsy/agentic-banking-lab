"""Offline inventory and independent reproduction of the published tables."""

import argparse
import csv
import hashlib
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from study_stats import base, report  # noqa: E402

groups = ["repeat", "main", "fresh", "second", "markers", "main-fix", "fresh-fix", "second-fix"]
root = base.parents[2]


def inventory():
    files = [
        p
        for p in base.rglob("*")
        if p.suffix in (".json", ".csv") and not p.name.startswith("review-")
    ]
    files += list(Path(__file__).parent.glob("study*.py"))
    files += [
        root / x
        for x in (
            "scripts/verification/memory_pilot.py",
            "scripts/verification/pilot_ui.py",
            "scripts/verification/score_memory_pilot.py",
            "services/memory_service/orchestrator.py",
            "services/banking_agent/app.py",
            "services/common/llm.py",
            "ui/app.js",
            "ui/styles.css",
        )
    ]
    files += [base / "design.md", base / "tables.md"]
    return "".join(
        hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        + "  "
        + p.relative_to(root).as_posix()
        + "\n"
        for p in sorted(files)
    )


def review():
    d = base / "main"
    with (d / "review-1.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    names = json.loads((d / "mapping.json").read_text(encoding="utf8"))
    fixed = json.loads((base / "main-fix/display.json").read_text(encoding="utf8"))["visible"]
    for r in rows.copy():
        code = names[r["code"]]
        if code.endswith("-P2"):
            names["f" + r["code"]] = code + "-fix"
            rows.append(
                dict(
                    r,
                    code="f" + r["code"],
                    answer_a=fixed[code + "-A"],
                    answer_b=fixed[code + "-B"],
                )
            )
    random.Random(171).shuffle(rows)
    assert len(rows) == 96
    mapping = {}
    for i, r in enumerate(rows, 1):
        mapping[str(i)] = names[r["code"]]
        r.update(code=i, UA="", UB="", D="", comment="")
    (base / "review-key.json").write_text(json.dumps(mapping, indent=2), encoding="utf8")
    for who in [1, 2]:
        with (base / f"review-{who}.csv").open("x", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--seal", action="store_true")
    args = p.parse_args()
    manifest = base / "SHA256SUMS"
    table = base / "tables.md"
    body = (
        "# Результаты автоматической оценки\n\n[Обозначения и ограничения](README.md)\n\n"
        + "".join("## " + g + "\n\n" + report(g) + "\n\n" for g in groups)
    )
    if args.seal:
        assert not manifest.exists()
        review()
        table.write_text(body, encoding="utf8")
        manifest.write_text(inventory(), encoding="utf8")
    assert table.read_text(encoding="utf8") == body
    assert manifest.read_text(encoding="utf8") == inventory()
    print("Verified", len(inventory().splitlines()), "files and", len(groups), "tables")


if __name__ == "__main__":
    main()
