import json
from pathlib import Path

import pytest

from scripts.verification.concurrency_score import summarize

FOLDER = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261224-concurrency"


@pytest.fixture
def rows():
    return [json.loads(line) for line in (FOLDER / "cases.jsonl").read_text("utf8").splitlines()]


def test_rebuild_concurrency(rows):
    result = summarize(rows[::-1])
    assert result == json.loads((FOLDER / "summary.json").read_text("utf8"))
    assert result["total"] == dict(
        groups=81, requests=702, ok=501, rejected=201, receipts=264, repeated_responses=237
    )
    assert result["by_case"]["opposite"]["receipts"] == 78
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize(rows + [rows[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"repeat": True},
        {"size": 8.0},
        {"confirmed": 7},
        {"receipts": 2},
        {"ok": 1},
        {"rejected": 1},
        {"by_kind": [0, 1, 0]},
        {"by_kind": [True, 0, 0]},
        {"balances": [79, 32]},
        {"confirm_ms": [float("inf")] * 8},
        {"execute_ms": [1] * 7},
    ],
)
def test_invalid_group(rows, change):
    next(row for row in rows if row["case"] == "transfer" and row["size"] == 8).update(change)
    with pytest.raises(ValueError):
        summarize(rows)


def test_impossible_investment_count(rows):
    row = next(row for row in rows if row["case"] == "mixed" and row["size"] == 2)
    row["by_kind"] = [1, 0, 1]
    with pytest.raises(ValueError):
        summarize(rows)
