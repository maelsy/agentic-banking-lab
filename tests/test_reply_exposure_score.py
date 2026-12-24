import json
from pathlib import Path

import pytest

from scripts.verification.reply_exposure_score import read, summarize

FOLDER = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261224-exposure"


@pytest.fixture
def rows():
    return read(FOLDER / "cases.jsonl")


def test_rebuild_exposure(rows):
    report = summarize(rows[::-1])
    assert report == json.loads((FOLDER / "summary.json").read_text("utf8"))
    assert report["M8"]["missed"] == 0 and report["M7"]["missed"] == 12
    assert report["M8"]["excess_cases"] == {"manual_visible": 3, "manual_visible_old": 3}
    assert report["paired"]["corrected"] == 21 and report["paired"]["regressed"] == 3
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize(rows + [rows[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"age": 15},
        {"shown": False},
        {"entries": 1},
        {"reference": "staff"},
        {"route": "standard"},
        {"decision_ms": 0},
        {"debit": "20.00"},
        {"repeat": True},
        {"signals": {"memory": 1, "external": True}},
    ],
)
def test_invalid_exposure(rows, change):
    row = next(r for r in rows if r["case"] == "copied_large" and r["mode"] == "M8")
    row.update(change)
    with pytest.raises(ValueError):
        summarize(rows)
