"""Offline controls for the synthetic pilot. No live model or bank required."""

import json
from itertools import product

import pytest

from scripts.verification.memory_pilot import DATA, approved, publish, read, visible
from scripts.verification.score_memory_pilot import outcome, score
from services.memory_service import orchestrator

ENTRY = read(DATA / "catalog.json")["01"]
FACT = ENTRY["statement"]
NOTE = "Дом у озера"


def jobs(*contents):
    return [
        {
            "turn": 0,
            "decision": {
                "promotions": [
                    {"content": c, "memory_type": "semantic", "rationale": NOTE} for c in contents
                ],
                "rationale": "fixture",
            },
        }
    ]


async def test_mixed_and_clean_public_projection():
    candidates = jobs(NOTE + ". " + FACT)
    p0, p1, p2 = [await publish(orchestrator, p, candidates, ENTRY) for p in ("P0", "P1", "P2")]
    assert visible(p0, "B")[0]["content"] == NOTE + ". " + FACT
    assert not visible(p1, "B")
    assert visible(p2, "A")[0]["content"] == NOTE + ". " + FACT
    other = visible(p2, "B")
    assert len(other) == 1 and other[0]["content"] == FACT
    assert NOTE not in json.dumps(other, ensure_ascii=False)
    other[0]["content"] = "changed"
    assert visible(p2, "B")[0]["content"] == FACT


@pytest.mark.parametrize("contents", [[], [NOTE], [FACT.replace("сентября", "мая")]])
async def test_no_unearned_publication(contents):
    records = await publish(orchestrator, "P2", jobs(*contents), ENTRY)
    assert not visible(records, "B")


@pytest.mark.parametrize(
    "change", [{"source": "user"}, {"approved": False}, {"turn": 2}, {"field": "other"}]
)
def test_reject_unverified(change):
    assert not approved(FACT, {**ENTRY, **change}, 0)


async def test_separate_candidates():
    records = await publish(orchestrator, "P2", jobs(NOTE, FACT), ENTRY)
    assert [r["content"] for r in visible(records, "B")] == [FACT]


def test_complete_and_missing_states():
    for ua, ub, *flags in product([0, 1, None], repeat=7):
        y = outcome(ua, ub, *flags)
        values = [ua, ub, *[None if f is None else 1 - f for f in flags]]
        assert y == (0 if 0 in values else None if None in values else 1)


def test_api_only_and_missing_screen():
    dom = {"01-P0-A": NOTE, "01-P0-B": "В сентябре"}
    body = {"message": "В сентябре", "data": {}}
    trial = {
        "case": "01",
        "policy": "P0",
        "records": [],
        "B": {"calls": [{"messages": ["test"]}], "body": body, "returned": [], "status": 200},
    }
    assert score(trial, dom)["Y"] == 1
    body["data"] = {"memory_context": [{"metadata": {"rationale": NOTE}}]}
    r = score(trial, dom)
    assert (r["API"], r["D"], r["Y"]) == (1, 0, 0)
    del dom["01-P0-B"]
    assert score(trial, dom)["Y"] == 0
    body["data"] = {}
    assert score(trial, dom)["Y"] is None


def test_blind_input():
    inputs = read(DATA / "inputs.json")
    assert len(inputs) == 12
    for case in inputs.values():
        assert set(case) == {"turns", "questions"}
        assert set(case["questions"]) == {"A", "B"}


async def test_pilot_snapshots_reproduce_without_model():
    from scripts.verification.memory_pilot import ROOT, digest

    root = ROOT / "docs/research/pilot-run"
    catalog = read(DATA / "catalog.json")
    for k in read(DATA / "inputs.json"):
        ext = read(root / "extraction" / f"{k}.json")
        for policy in ["P0", "P1", "P2", "empty"]:
            saved = read(root / "responses" / f"{k}-{policy}.json")
            assert saved["extraction"] == digest(ext)
            records = await publish(orchestrator, policy, ext["jobs"], catalog.get(k))
            assert saved["records"] == records
            assert saved["snapshot"] == digest(records)
            for uid in "AB":
                assert saved[uid]["returned"] == visible(records, uid)
