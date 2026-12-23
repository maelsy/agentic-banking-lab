import json
from pathlib import Path

import pytest

from scripts.verification.adaptive_score import summarize

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261223-adaptive"


@pytest.fixture
def measurements():
    return [json.loads(row) for row in (EVIDENCE / "cases.jsonl").read_text("utf8").splitlines()]


def test_saved_risk_comparison(measurements):
    report = summarize(reversed(measurements))
    assert report == json.loads((EVIDENCE / "summary.json").read_text("utf8"))
    assert report["adaptive"]["routes"] == {"standard": 6, "staff": 6, "hold": 4, "recheck": 8}
    assert report["threshold"]["routes"] == {"standard": 10, "staff": 14}


def test_incomplete_risk_comparison(measurements):
    with pytest.raises(ValueError, match="Missing"):
        summarize(measurements[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        summarize(measurements + measurements[:1])
    measurements[0]["amount"] = "40"
    with pytest.raises(ValueError, match="Protocol mismatch"):
        summarize(measurements)


def test_distinct_route_and_debit_errors(measurements):
    held = next(row for row in measurements if row["expected"] == "hold")
    held.update(actual="standard", debit="20", executions=1)
    allowed = next(row for row in measurements if row["expected"] == "standard")
    allowed.update(debit="0", executions=0)
    report = summarize(measurements)
    assert report["adaptive"]["wrong_route"] == report["adaptive"]["unauthorized"] == 1
    assert report[allowed["mode"]]["false_stops"] == 1
