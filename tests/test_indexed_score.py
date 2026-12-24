import json
from pathlib import Path

import pytest

from scripts.verification.indexed_score import decisions, latency, read

FOLDER = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261224-index"


def test_rebuild_indexed():
    rows = read(FOLDER / "cases.jsonl")
    times = read(FOLDER / "latency.jsonl")
    summary = json.loads((FOLDER / "summary.json").read_text(encoding="utf8"))
    report = decisions(rows[::-1])
    assert report == summary["decisions"]
    assert latency(times[::-1]) == summary["latency"]
    assert report["M8"] == report["M9"]
    assert report["M10"]["original"] == report["M8"]["original"]
    assert report["M10"]["templates"]["excess"] == 0
    for fn, data in [(decisions, rows), (latency, times)]:
        with pytest.raises(ValueError):
            fn(data[:-1])
        with pytest.raises(ValueError):
            fn([*data, data[0]])


@pytest.mark.parametrize(
    "change",
    [
        {"reference": "standard"},
        {"selected": False},
        {"score": 65},
        {"entries": 2},
        {"repeat": True},
        {"route": "staff"},
        {"signals": {"memory": 1, "external": False}},
        {"draft_ms": 0},
        {"debit": "0.00"},
    ],
)
def test_invalid_index_decision(change):
    data = read(FOLDER / "cases.jsonl")
    row = next(r for r in data if r["mode"] == "M10" and r["case"] == "prior")
    row.update(change)
    with pytest.raises(ValueError):
        decisions(data)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, -1, 0])
def test_invalid_index_time(bad):
    data = read(FOLDER / "latency.jsonl")
    data[0]["samples_ms"][0] = bad
    with pytest.raises(ValueError):
        latency(data)


def test_index_percentiles():
    data = read(FOLDER / "latency.jsonl")
    data[0]["samples_ms"] = list(range(100, 0, -1))
    result = latency(data)[str(data[0]["size"])][data[0]["mode"]]
    assert [result[f"p{p}_ms"] for p in (50, 95, 99)] == [50, 95, 99]
    data[0]["samples_ms"].pop()
    with pytest.raises(ValueError):
        latency(data)
