"""Verify the lifecycle boundary at a newly created bank intent."""

import pytest
from test_abs_approval import CUSTOMER, authorization, bank_db, signing_key
from test_banking_contract import flow
from test_memory_isolation import memory_db
from test_memory_lifecycle import lab
from test_memory_origin import AGENT, configure, draft, seed

__all__ = ["flow", "authorization", "bank_db", "signing_key", "memory_db", "lab"]


async def prepare_and_score(flow):
    result, body, headers = await draft(flow, "flight")
    assert not result["memories"]
    response = await flow.bank.post("/approval/intents", headers=headers, json=body)
    key = response.raise_for_status().json()["id"]
    response = await flow.bank.post(
        f"/approval/intents/{key}/confirm",
        headers=flow.browser,
        json={"memory": False, "external": False},
    )
    return response.raise_for_status().json()["risk"]["score"]


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("level", [4, 7])
async def test_bank_scores_only_published_source(flow, lab, monkeypatch, level):
    configure(flow, monkeypatch, level)
    await seed(flow, monkeypatch, "flight")
    path = f"/api/v1/reviews/{AGENT}/{CUSTOMER}"
    (record,) = (await lab.admin.get(path)).raise_for_status().json()["records"]
    decision_path = f"{path}/{record['id']}"
    assert await prepare_and_score(flow) == 25
    (
        await lab.admin.post(decision_path, json={"decision": "approve", "reason": "test"})
    ).raise_for_status()
    flow.intent = "general"
    first = await flow.chat("Справка")
    assert [row["id"] for row in first["memories"]] == [record["id"]]
    await flow.chat("Продолжить")
    assert await prepare_and_score(flow) == 65
    result = await lab.admin.post(decision_path, json={"decision": "revoke", "reason": "test"})
    assert result.raise_for_status().json()["affected_descendants"] == 2
    assert await prepare_and_score(flow) == 25
    later = await flow.chat("Справка")
    assert not later["memories"]
    assert not any(row.get("history_id") for row in later["conversation_history"])
    await flow.ledger(0)
