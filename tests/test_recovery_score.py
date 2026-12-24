import json
from pathlib import Path

import pytest

from scripts.verification.recovery_score import summarize

FOLDER = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261224-recovery"


@pytest.fixture
def rows():
    return [json.loads(line) for line in (FOLDER / "cases.jsonl").read_text("utf8").splitlines()]


def test_summary(rows):
    result = summarize(rows[::-1])
    assert result == json.loads((FOLDER / "summary.json").read_text("utf8"))
    assert result["recovery"] == {"no_receipt": 24, "completed": 15}
    assert result["extra_entries"] == 0
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize(rows + [rows[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"repeat": True},
        {"first_entries": 0},
        {"final_entries": 2},
        {"same_receipt": 1},
        {"recovery": "no_receipt"},
        {"bank_calls_before": 0},
        {"reads": 1},
        {"error": 409},
    ],
)
def test_reject_inconsistent_observation(rows, change):
    next(row for row in rows if row["case"] == "lost_reply").update(change)
    with pytest.raises(ValueError):
        summarize(rows)
