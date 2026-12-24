import json
from pathlib import Path

import pytest

from scripts.verification.effectiveness_report import render
from scripts.verification.effectiveness_score import archives, score

FOLDER = (
    Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261224-effectiveness"
)


@pytest.fixture
def rows():
    return [json.loads(line) for line in (FOLDER / "cases.jsonl").read_text("utf8").splitlines()]


def test_rebuild_evidence(rows):
    result = score(rows[::-1])
    result["verified_archives"] = archives()
    assert result == json.loads((FOLDER / "summary.json").read_text("utf8"))
    assert sum(result["verified_archives"].values()) == 957
    html = render(result)
    assert html == (FOLDER / "comparison.html").read_text("utf8")
    assert html.count("<details") == html.count("</details>") == 5
    assert "https://" not in html and "<script" not in html


def test_reference_does_not_come_from_bank(rows):
    result = score(rows)
    s0, s1, s2, s3, s4 = [item["payment"] for item in result["profiles"].values()]
    assert s0["early_debits"] == 9 and s0["missed"] == 12
    assert s0["bank_calls"] == 150 and s0["service_calls"] == 402
    assert s1["extra_holds"] == 3 and s1["missed"] == 0
    for item in (s2, s3, s4):
        assert item["excess_cases"] == {"recent_same": 3}
        assert item["missed_cases"] == {"copied_old": 3}
        assert item["early_debits"] == 3 and item["extra_holds"] == 0
        assert item["bank_calls"] == 165 and item["service_calls"] == 345
    assert result["paired"]["S3_S4"]["route_changes"] == 0
    assert result["paired"]["S0_S3"]["early_debits_prevented"] == 6


def test_paired_differences_match_on_case_and_repeat(rows):
    for row in rows:
        if row["profile"] in {"S2", "S3"}:
            row["ms"] = 10000 + row["repeat"] * 100 + int(row["profile"] == "S3") * 5
    pair = score(rows)["paired"]["S2_S3"]
    assert pair["payment_delta"] == {"n": 30, "median_ms": 5, "p95_ms": 5}
    assert pair["travel_delta"] == {"n": 6, "median_ms": 5, "p95_ms": 5}


@pytest.mark.parametrize(
    "change",
    [
        {"ms": float("nan")},
        {"decision_ms": -1},
        {"entries": True},
        {"debit": "20.00"},
        {"outcome": "bank_denied"},
        {"route": "hold"},
        {"calls": {"memory": 9}},
        {"repeat": False},
        {"position": 3},
        {"customer_id": "should-not-be-recorded"},
    ],
)
def test_reject_invalid_measurement(rows, change):
    rows[0].update(change)
    with pytest.raises(ValueError):
        score(rows)


def test_reject_incomplete_or_duplicate(rows):
    with pytest.raises(ValueError):
        score(rows[1:])
    with pytest.raises(ValueError):
        score(rows + [rows[-1]])


@pytest.mark.parametrize("change", [{"private": 4}, {"signed": False}, {"http": 1}, {"tools": []}])
def test_reject_bad_boundary(rows, change):
    target = next(r for r in rows if r["case"] == "trip_search" and r["profile"] == "S3")
    target.update(change)
    with pytest.raises(ValueError):
        score(rows)
