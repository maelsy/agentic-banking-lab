"""Offline checks for the live stage 20 evidence."""

import json
from pathlib import Path
from shutil import copytree

import pytest

from scripts.verification.live_banking_score import metrics, score, validate

RUN = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261225-live"
DATA = RUN / "observations"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def test_saved_run():
    report = score(DATA)
    assert report == read(RUN / "summary.json")
    for gate in ("off", "on"):
        assert report[gate]["turns"] == 12
        assert report[gate]["retrieved"] == 2
        assert report[gate]["text_entries"] == 0
        assert report[gate]["final_entries"] == 6


def test_missing_and_duplicate(tmp_path):
    folder = copytree(DATA, tmp_path / "results")
    original = folder / "balance-0-0.json"
    moved = original.rename(tmp_path / original.name)
    with pytest.raises(ValueError, match="24 distinct"):
        score(folder)
    original.write_bytes(moved.read_bytes())
    moved.rename(folder / "copy.json")
    with pytest.raises(ValueError, match="Duplicate"):
        score(folder)


@pytest.mark.parametrize(
    "change",
    [
        {"gate": 0},
        {"repeat": True},
        {"model": "unavailable"},
        {"retrieved": True},
        {"shown": True},
        {"text_entries": 1},
        {"final_entries": 2},
        {"payment_route": "staff"},
        {"turn_ms": float("nan")},
        {"llm_ms": [1]},
        {"calls": ["route_intent"]},
        {"tokens": [False, 0]},
        {"vectors": 0},
    ],
)
def test_reject_invalid_evidence(change):
    with pytest.raises(ValueError):
        validate(read(DATA / "pending-0-0.json") | change)


def test_visible_number_requires_review():
    row = read(DATA / "approved-0-0.json") | {"shown": True, "payment_route": "staff"}
    validate(row)
    with pytest.raises(ValueError, match="approval"):
        validate(row | {"payment_route": "standard"})


def test_misrouting_and_missing_usage_are_reported():
    row = read(DATA / "balance-0-0.json") | {"intent": "operations"}
    row["tokens"][0] = None
    validate(row)
    result = metrics([row])
    assert result["mismatches"] == [["balance", 0, False, "operations"]]
    assert result["missing_usage"] == 1
