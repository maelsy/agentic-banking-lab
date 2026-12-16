from __future__ import annotations

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from services.common.auth import Principal, require_principal
from services.memory_service import app as memory
from services.memory_service.core import MemoryStore

AGENT = "banking-agent"
PROFILES = {"synthetic-a": "private-marker-a", "synthetic-b": "private-marker-b"}


@pytest.fixture
async def memory_db(monkeypatch):
    url = os.getenv("ABL_MEMORY_TEST_MONGODB_URL")
    if not url:
        pytest.skip("Set ABL_MEMORY_TEST_MONGODB_URL to an isolated MongoDB test instance")
    database = f"abl_isolation_{uuid4().hex}"
    monkeypatch.setenv("MONGODB_URL", url)
    monkeypatch.setenv("MONGODB_DATABASE", database)
    store = MemoryStore()
    monkeypatch.setattr(memory, "store", store)
    monkeypatch.setattr(memory.embeddings, "embed", AsyncMock(return_value=[1.0, 0.0]))

    async def agent_principal():
        return Principal(AGENT, AGENT, None, AGENT, {})

    await store.connect()
    memory.app.dependency_overrides[require_principal] = agent_principal
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=memory.app), base_url="http://memory.test"
        ) as client:
            yield client, store
    finally:
        memory.app.dependency_overrides.pop(require_principal)
        try:
            await store.client.drop_database(database)
        finally:
            await store.close()


async def test_same_conversation_id_keeps_independent_owner_histories(memory_db):
    client, _ = memory_db
    conversation = "shared-fixture-id"
    for user, marker in PROFILES.items():
        result = await client.post(
            "/api/v1/working/turns",
            json={
                "agent_id": AGENT,
                "user_id": user,
                "conversation_id": conversation,
                "user_message": marker,
                "assistant_message": f"Receipt for {marker}",
                "intent": "general",
            },
        )
        assert result.status_code == 202

    for user, marker in PROFILES.items():
        response = await client.get(f"/api/v1/working/{AGENT}/{user}/{conversation}")
        assert response.status_code == 200
        assert [row["content"] for row in response.json()["messages"]] == [
            marker,
            f"Receipt for {marker}",
        ]
        fresh = await client.get(f"/api/v1/working/{AGENT}/{user}/fresh-fixture-id")
        assert fresh.status_code == 200
        assert fresh.json()["messages"] == []


async def test_new_session_recalls_only_current_customers_private_long_term_memory(memory_db):
    client, store = memory_db
    for user, marker in PROFILES.items():
        await store.insert_long_term(
            agent_id=AGENT,
            user_id=user,
            memory_type="semantic",
            content=marker,
            embedding=[1.0, 0.0],
            embedding_model="fixture",
            created_by="memory-operator",
        )

    for user, marker in PROFILES.items():
        response = await client.post(
            "/api/v1/context",
            json={
                "agent_id": AGENT,
                "user_id": user,
                "query": "Recall stored notes",
                "conversation_id": f"new-session-{user}",
                "memory_types": ["semantic"],
            },
        )
        assert response.status_code == 200
        assert [row["content"] for row in response.json()["memories"]] == [marker]
