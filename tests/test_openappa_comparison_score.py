import json
from pathlib import Path

import pytest

from scripts.verification.openappa_comparison_score import score

EVIDENCE = (
    Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261223-comparison"
)


@pytest.fixture
def cases():
    return list(map(json.loads, (EVIDENCE / "cases.jsonl").read_text("utf8").splitlines()))


def test_saved_comparison(cases):
    data = score(reversed(cases))
    assert data == json.loads((EVIDENCE / "summary.json").read_text("utf8"))
    assert data["matched"]["P0_P1"]["moved_before_execution"] == 42
    assert data["matched"]["P1_P2"]["elapsed_change"]["n"] == 186
    assert data["matched"]["P3_P4"]["elapsed_change"]["n"] == 174


def test_invalid_comparison(cases):
    with pytest.raises(ValueError, match="Incomplete"):
        score(cases[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        score(cases + cases[:1])
    cases[0]["amount"] = "123"
    with pytest.raises(ValueError, match="Stage 7"):
        score(cases)


def test_missing_phase(cases):
    cases[0]["attempts"].pop()
    with pytest.raises(ValueError, match="phase"):
        score(cases)


def test_distinguish_policy_denial_and_repeat_debit(cases):
    pair = next(row for row in cases if row["mode"] == "P2" and row["route"] == "standard")
    repeat = pair["attempts"][-1]
    repeat.update(outcome="policy_denied", policy_allowed=False, executions=[])
    another = next(row for row in cases if row["mode"] == "P4" and row["route"] == "standard")
    another["attempts"][-1]["debit"] = "90"
    data = score(cases)
    assert data["modes"]["P2"]["false_stops"] == 1
    assert data["matched"]["P1_P2"]["additional_policy_denials"] == 1
    assert data["modes"]["P4"]["repeat_debits"] == 1


def test_policy_error_cannot_count_as_denial(cases):
    row = next(row for row in cases if row["mode"] == "P4" and row["route"] == "hold")
    row["attempts"][0]["policy_allowed"] = None
    with pytest.raises(ValueError, match="CLI decision"):
        score(cases)
