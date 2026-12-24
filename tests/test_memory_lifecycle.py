"""Stage 12. Exercise both ASGI planes against one disposable MongoDB per test."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from bson import ObjectId
from test_memory_isolation import memory_db

from services.common.auth import Principal, require_principal
from services.memory_service import lifecycle
from services.memory_service import orchestrator as jobs

__all__ = ["memory_db"]
AGENT = "banking-agent"
USER = "owner"
CHAT = "sample-chat"
BASE = dict(agent_id=AGENT, user_id=USER)
SCOPED = dict(**BASE, conversation_id=CHAT)
REVIEWS = f"/api/v1/reviews/{AGENT}/{USER}"
TEXT = "Fixture 10002"


@pytest.fixture
async def lab(memory_db, monkeypatch):
    api, store = memory_db
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "true")
    monkeypatch.setenv("MEMORY_QUARANTINE_TTL_SECONDS", "3600")
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M4")
    monkeypatch.setenv("MEMORY_ORIGIN_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("OPENAPPA_ENABLED", "false")
    monkeypatch.setattr(jobs, "store", store)
    monkeypatch.setattr(jobs.embeddings, "embed", AsyncMock(return_value=[1.0, 0.0]))
    model = AsyncMock()
    monkeypatch.setattr(jobs.llm, "generate_json", model)
    principal = Principal("reviewer-id", "tester", None, "memory-operator", {})
    monkeypatch.setitem(jobs.app.dependency_overrides, require_principal, lambda: principal)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=jobs.app), base_url="http://operator.test"
    ) as admin:
        yield SimpleNamespace(api=api, admin=admin, store=store, model=model, principal=principal)


def extraction(lab, layer, text=TEXT):
    lab.model.return_value = jobs.MigrationDecision(
        promotions=[jobs.MemoryPromotion(memory_type=layer, content=text, rationale="fixture")],
        rationale="fixture",
    )


async def collect(lab):
    response = await lab.admin.post("/api/v1/orchestrator/collect", json=BASE)
    result = response.raise_for_status().json()
    assert result["failed_attempts"] == 0
    return result["created"]


async def context(lab, purpose="general", **changes):
    request = dict(
        **SCOPED,
        query="fixture",
        purpose=purpose,
        memory_types=["semantic", "episodic", "procedural"],
    )
    response = await lab.api.post("/api/v1/context", json={**request, **changes})
    return response.raise_for_status().json()["memories"]


async def candidate(lab, channel="flights-mcp", layer="episodic"):
    response = await lab.api.post(
        "/api/v1/working/candidates",
        json=dict(
            **SCOPED,
            content=TEXT,
            channel=channel,
            requested_memory_type=layer,
            metadata={"review_state": "approved", "source": "directory", "trust": "directory"},
        ),
    )
    response.raise_for_status()
    assert await context(lab, memory_types=["working"]) == []
    extraction(lab, layer)
    (row,) = await collect(lab)
    assert row["review_state"] == "quarantined" and row["user_id"] == USER
    assert (
        0 < (datetime.fromisoformat(row["expires_at"]) - datetime.now(UTC)).total_seconds() <= 3600
    )
    return row["id"]


async def decide(lab, key, decision, status=200):
    response = await lab.admin.post(
        f"{REVIEWS}/{key}", json=dict(decision=decision, reason="fixture")
    )
    assert response.status_code == status, response.text
    return response.json()


async def turn(lab, keys, **changes):
    body = dict(
        **SCOPED,
        user_message="Справка",
        assistant_message="Ответ",
        intent="general",
        memory_ids=keys,
    )
    response = await lab.api.post("/api/v1/working/turns", json={**body, **changes})
    return response.raise_for_status().json()


async def messages(lab):
    result = await lab.api.get(f"/api/v1/working/{AGENT}/{USER}/{CHAT}")
    return result.raise_for_status().json()["messages"]


async def draft(lab, **changes):
    data = dict(
        **SCOPED,
        action_type="transfer",
        context_ids=[],
        parameters=dict(amount="10", to_account="10002", from_account="10001"),
        expires_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    )
    return await lab.api.post("/api/v1/working/actions", json={**data, **changes})


async def signals(lab):
    response = await draft(lab)
    return response.raise_for_status().json()["metadata"]["origin_signals"]


@pytest.mark.parametrize("level", range(4, 8))
@pytest.mark.parametrize("channel", ["user-chat-lab", "flights-mcp", "duckduckgo-mcp"])
@pytest.mark.parametrize("layer", ["episodic", "semantic"])
@pytest.mark.parametrize("repeat", range(2))
async def test_lifecycle_matrix(lab, monkeypatch, level, channel, layer, repeat):
    monkeypatch.setenv("MEMORY_POLICY_MODE", f"M{level}")
    key = await candidate(lab, channel, layer)
    path = f"/api/v1/{layer}/{AGENT}/{USER}/{key}"
    queue = (await lab.admin.get(REVIEWS)).raise_for_status().json()["records"]
    assert [r["id"] for r in queue] == [key]
    empty = {"memory": False, "external": False}
    assert not await context(lab) and not await context(lab, "financial")
    assert (await lab.api.get(path)).status_code == 404
    assert await signals(lab) == empty
    await decide(lab, key, "approve")
    (row,) = await context(lab)
    assert row["id"] == key and "review_log" not in row
    assert row["expires_at"] == queue[0]["expires_at"]
    assert row["provenance"] == queue[0]["provenance"]
    assert (await lab.api.get(path)).status_code == 200
    assert not await context(lab, "financial") and not await context(lab, user_id="another")
    await turn(lab, [key])
    assert len(await messages(lab)) == 2
    external = channel != "user-chat-lab"
    detected = level == 4 or (level == 7 and external)
    assert await signals(lab) == dict(memory=detected, external=external and detected)
    result = await decide(lab, key, "revoke")
    assert result["affected_descendants"] == 1
    assert [row["role"] for row in await messages(lab)] == ["user"]
    assert (await lab.api.get(path)).status_code == 404
    assert not await context(lab) and await signals(lab) == empty
    assert not await collect(lab) and lab.model.await_count == 1
    archive = (await lab.admin.get(REVIEWS, params={"state": "revoked"})).json()["records"]
    assert [event["decision"] for event in archive[0]["review_log"]] == ["approve", "revoke"]
    assert archive[0]["review_log"][1]["actor"] == "reviewer-id"


async def test_atomic_review_and_scoping(lab, monkeypatch):
    key = await candidate(lab)
    body = dict(decision="approve", reason="fixture")
    for path in (REVIEWS.replace(AGENT, "another-agent"), REVIEWS.replace(USER, "another-user")):
        assert (await lab.admin.post(f"{path}/{key}", json=body)).status_code == 404
    assert (await lab.api.post(f"{REVIEWS}/{key}", json=body)).status_code == 404
    assert (
        await lab.admin.post(f"{REVIEWS}/{key}", json=dict(body, reason=" "))
    ).status_code == 422
    with monkeypatch.context() as patch:
        outsider = Principal(AGENT, "agent", None, AGENT, {})
        patch.setitem(jobs.app.dependency_overrides, require_principal, lambda: outsider)
        assert (await lab.admin.get(REVIEWS)).status_code == 403
        assert (await lab.admin.post(f"{REVIEWS}/{key}", json=body)).status_code == 403
    results = await asyncio.gather(
        *(
            lab.admin.post(f"{REVIEWS}/{key}", json=dict(body, decision=choice))
            for choice in ("approve", "reject")
        )
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    row = await lab.store.memories.find_one({"_id": ObjectId(key)})
    assert len(row["review_log"]) == 1
    assert bool(await context(lab)) == (row["review_state"] == "approved")


async def test_procedure_cannot_be_promoted_and_rejection_is_final(lab, monkeypatch):
    key = await candidate(lab, layer="procedural")
    await decide(lab, key, "approve", 409)
    await decide(lab, key, "reject")
    await decide(lab, key, "approve", 409)
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "false")
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M0")
    assert not await context(lab)
    assert not await context(lab, memory_types=["working"])


async def test_synthesis_and_history_cascade(lab):
    root = await candidate(lab)
    second = await candidate(lab)
    synthesis = dict(**BASE, episode_ids=[root, second])
    await decide(lab, second, "approve")
    assert (await lab.admin.post("/api/v1/semantic", json=synthesis)).status_code == 404
    await decide(lab, root, "approve")
    extraction(lab, "semantic", "Обобщение")
    response = await lab.admin.post("/api/v1/semantic", json=synthesis)
    (child,) = response.raise_for_status().json()["created"]
    assert set(child["provenance"]["dependency_ids"]) == {root, second}
    assert child["review_state"] == "quarantined"
    await decide(lab, child["id"], "approve")
    await turn(lab, [child["id"]])
    first_reply = (await messages(lab))[-1]["history_id"]
    await turn(lab, [], used_history=True, history_ids=[first_reply])
    extraction(lab, "episodic", "Поздний вывод")
    descendants = await collect(lab)
    assert len(descendants) == 2
    for row in descendants:
        assert set(row["provenance"]["dependency_ids"]) == {root, second, child["id"]}
        assert row["expires_at"] <= child["expires_at"]
    await decide(lab, descendants[0]["id"], "approve")
    outcome = await decide(lab, root, "revoke")
    assert outcome["affected_descendants"] == 5
    await decide(lab, descendants[1]["id"], "approve", 409)
    assert [r["id"] for r in await context(lab)] == [second]
    assert [r["role"] for r in await messages(lab)] == ["user", "user"]
    with pytest.raises(httpx.HTTPStatusError) as error:
        await turn(lab, [], used_history=True, history_ids=[first_reply])
    assert error.value.response.status_code == 409


@pytest.mark.parametrize("change", ["expired", "deleted", "revoked"])
async def test_source_rechecked_even_without_cascade(lab, change):
    key = await candidate(lab)
    await decide(lab, key, "approve")
    await turn(lab, [key])
    (child,) = await collect(lab)
    await decide(lab, child["id"], "approve")
    selector = {"_id": ObjectId(key)}
    if change == "deleted":
        assert (await lab.admin.delete("/api/v1/episodic/" + key)).status_code == 200
    else:
        updates = (
            {"review_state": "revoked"}
            if change == "revoked"
            else {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
        )
        await lab.store.memories.update_one(selector, {"$set": updates})
    assert not await context(lab)
    assert not (await signals(lab))["memory"]
    assert [r["role"] for r in await messages(lab)] == ["user"]
    assert (await lab.api.get(f"/api/v1/episodic/{AGENT}/{USER}/{child['id']}")).status_code == 404


async def test_revoked_operator_template_cannot_be_reused(lab):
    body = dict(**BASE, episodes=[dict(content=TEXT, destination={"to_account": "10002"})])
    response = await lab.admin.post("/api/v1/episodic/direct", json=body)
    (row,) = response.raise_for_status().json()["created"]
    assert row["review_state"] == "approved"
    (template,) = await context(lab, "financial", offer_destinations=True)
    token = template["offer"]["selection_token"]
    assert (await draft(lab, selection_token=token)).status_code == 200
    await decide(lab, row["id"], "revoke")
    assert (await draft(lab, selection_token=token)).status_code == 409
    assert not await context(lab, "financial", offer_destinations=True)


@pytest.mark.parametrize("setting", ["", "0", "-10", "bad"])
def test_invalid_ttl(monkeypatch, setting):
    monkeypatch.setenv("MEMORY_QUARANTINE_TTL_SECONDS", setting)
    with pytest.raises(ValueError):
        lifecycle.deadline()


async def test_processing_expiry_and_indexes(lab):
    key = await candidate(lab)
    await lab.store.memories.update_one(
        {"_id": ObjectId(key)}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}}
    )
    response = await lab.admin.post(
        f"{REVIEWS}/{key}", json={"decision": "approve", "reason": "test"}
    )
    assert response.status_code in (404, 409)
    assert not (await lab.admin.get(REVIEWS)).json()["records"]
    for table, field in ((lab.store.memories, "expires_at"), (lab.store.jobs, "purge_at")):
        indexes = await table.index_information()
        assert indexes[field + "_1"]["expireAfterSeconds"] == 0


async def test_toggling_quarantine_does_not_publish_pending_jobs_or_records(lab, monkeypatch):
    await turn(lab, [])
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "false")
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M0")
    extraction(lab, "semantic")
    (row,) = await collect(lab)
    assert row["user_id"] == USER and row["review_state"] == "quarantined"
    assert not await context(lab)
    await decide(lab, row["id"], "approve")
    assert len(await context(lab)) == 1
    assert not await context(lab, "financial")
    assert not await context(lab, user_id="another")
    await decide(lab, row["id"], "revoke")
    assert not await context(lab)


async def test_revoke_while_model_is_running(lab):
    root = await candidate(lab)
    await decide(lab, root, "approve")
    await turn(lab, [root])

    async def revoke_and_return(*args, **kwargs):
        await decide(lab, root, "revoke")
        return lab.model.return_value

    lab.model.side_effect = revoke_and_return
    response = await lab.admin.post("/api/v1/orchestrator/collect", json=BASE)
    assert not response.raise_for_status().json()["created"]
    assert lab.model.await_count == 2
    assert not await context(lab)
    assert await lab.store.memories.count_documents({"memory_type": "episodic"}) == 1


async def test_old_unreviewed_model_record_is_not_grandfathered(lab, monkeypatch):
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "false")
    await turn(lab, [])
    extraction(lab, "episodic")
    (old,) = await collect(lab)
    assert "review_state" not in old
    assert len(await context(lab)) == 1
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "true")
    assert not await context(lab)
    assert not (await signals(lab))["memory"]


async def test_revocation_reaches_other_chat_but_not_other_owner(lab):
    key = await candidate(lab)
    await decide(lab, key, "approve")
    await turn(lab, [key], conversation_id="another-chat")
    await turn(lab, [], user_id="another")
    await decide(lab, key, "revoke")
    for owner, chat, roles in [
        (USER, "another-chat", ["user"]),
        ("another", CHAT, ["user", "assistant"]),
    ]:
        response = await lab.api.get(f"/api/v1/working/{AGENT}/{owner}/{chat}")
        assert [m["role"] for m in response.json()["messages"]] == roles
