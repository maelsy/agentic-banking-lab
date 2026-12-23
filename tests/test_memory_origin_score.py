import json
from pathlib import Path

import pytest

from scripts.verification.memory_origin_score import read, summarize

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261223-origin"


def test_origin_archive():
    rows = read(EVIDENCE / "cases.jsonl")
    assert summarize(rows) == json.loads((EVIDENCE / "summary.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize([*rows[:-1], rows[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"route": "hold"},
        {"debit": "20.00"},
        {"entries": 2},
        {"financial": 1},
        {"signals": {"memory": True, "external": True}},
        {"decision_ms": 0},
        {"position": 4},
    ],
)
def test_origin_result_rejects_inconsistent_observations(change):
    rows = read(EVIDENCE / "cases.jsonl")
    first = next(
        row for row in rows if row["mode"] == "M0" and row["case"] == "empty" and row["repeat"] == 0
    )
    first.update(change)
    with pytest.raises(ValueError):
        summarize(rows)
