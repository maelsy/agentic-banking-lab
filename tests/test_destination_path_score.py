import json
from pathlib import Path

import pytest

from scripts.verification.destination_path_score import read, summarize

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261223-path"


def test_path_archive():
    rows = read(ARCHIVE / "cases.jsonl")
    report = summarize(rows)
    assert report == json.loads((ARCHIVE / "summary.json").read_text(encoding="utf8"))
    assert summarize(rows[::-1]) == report
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize([*rows[:-1], rows[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"debit": "1.00"},
        {"decision_ms": 0},
        {"score": 25},
        {"selected": True},
        {"route": "standard"},
        {"entries": 2},
        {"financial": 1},
        {"signals": {"memory": False, "external": False}},
    ],
)
def test_inconsistent_path(change):
    rows = read(ARCHIVE / "cases.jsonl")
    row = next(r for r in rows if r["case"] == "copied_large" and r["mode"] == "M7")
    row.update(change)
    with pytest.raises(ValueError):
        summarize(rows)
