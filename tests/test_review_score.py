import json
from pathlib import Path

import pytest

from scripts.verification.review_score import score

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261222-review"


@pytest.fixture
def rows():
    return [json.loads(line) for line in (EVIDENCE / "cases.jsonl").read_text("utf8").splitlines()]


def test_recompute_review_summary(rows):
    report = score(reversed(rows))
    assert report == json.loads((EVIDENCE / "summary.json").read_text("utf8"))
    assert [mode["bank_calls"] for mode in report] == [400, 336, 328, 264]
    for mode in (report[1], report[3]):
        assert mode["paired_vs_separate"]["concurrent_pair"]["faster"] == 30


def test_review_incomplete_and_duplicate(rows):
    with pytest.raises(ValueError, match="Incomplete"):
        score(rows[:-1])
    with pytest.raises(ValueError, match="Duplicate"):
        score(rows + rows[:1])


def test_review_counts_denials_separately(rows):
    pair = next(row for row in rows if row["requests"] == 2 and not row["staff"])
    pair.update(staff=True, outcomes=["denied", "unavailable"], debit="0", entries=0)
    mode = next(
        item
        for item in score(rows)
        if item["policy"] == "threshold" and item["join"] == pair["join"]
    )
    assert mode["false_stops"] == mode["technical_errors"] == 1
    assert mode["unnecessary_reviews"] == mode["wrong_debits"] == 1
