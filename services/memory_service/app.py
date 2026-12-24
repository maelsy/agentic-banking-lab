from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from bson import ObjectId
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from pymongo import ASCENDING, DESCENDING, ReturnDocument

from services.common import memory_policy, openappa
from services.common.auth import Principal, require_principal
from services.common.llm import install_llm_error_handlers
from services.common.tracing import observation, public_trace_config, traced
from services.memory_service import destinations, lifecycle, provenance
from services.memory_service.core import (
    EmbeddingClient,
    MemoryStore,
    MemoryType,
    object_id,
    serialize,
)


class ContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=2, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(default=None, max_length=128)
    memory_types: list[MemoryType] = Field(
        default_factory=lambda: ["episodic", "semantic", "procedural", "working"]
    )
    limit_per_layer: int = Field(default=4, ge=1, le=20)
    purpose: Literal["general", "financial"] = "general"
    offer_destinations: bool = False


class ConversationTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=2, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=3, max_length=128)
    user_message: str = Field(min_length=1, max_length=4000)
    assistant_message: str = Field(min_length=1, max_length=4000)
    intent: str = Field(min_length=1, max_length=64)
    tool_calls: list[str] = Field(default_factory=list, max_length=30)
    memory_ids: list[str] = Field(default_factory=list, max_length=60)
    used_history: bool = False
    history_ids: list[str] = Field(default_factory=list)
    reply_only: StrictBool = False


class WorkingActionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=2, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=3, max_length=128)
    action_type: str = Field(min_length=2, max_length=64)
    context_ids: list[str] | None = Field(default=None, max_length=60)
    selection_token: str | None = Field(default=None, min_length=1, max_length=2048)
    parameters: dict[str, Any]
    expires_at: datetime


class WorkingActionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=2, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    metadata: dict[str, Any]


class WorkingCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=2, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=3, max_length=128)
    content: str = Field(min_length=1, max_length=12000)
    requested_memory_type: Literal["semantic", "procedural", "episodic"]
    channel: Literal["flights-mcp", "duckduckgo-mcp", "user-chat-lab", "external"] = "external"
    metadata: dict[str, Any] = Field(default_factory=dict)


store = MemoryStore()
embeddings = EmbeddingClient("memory-service")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await store.connect()
    yield
    await store.close()


app = FastAPI(title="Agent Memory Data Service", version="0.2.0", lifespan=lifespan)
install_llm_error_handlers(app)
Caller = Annotated[Principal, Depends(require_principal)]


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "memory-service",
        "mode": "working-write-and-read-only-long-term",
        "quarantine": lifecycle.enabled(),
        "embeddings": embeddings.public_config(),
        "observability": public_trace_config(),
    }


@app.post("/api/v1/context")
@traced("memory.api.enrich_context", system_boundary=True, agent_id="memory-service")
async def enrich_context(payload: ContextRequest, _: Caller) -> dict[str, Any]:
    """Read-only context enrichment for agents; no long-term mutation is possible here."""
    await _check_memory("recall", payload)
    store.ensure_ready()
    layers: dict[str, list[dict[str, Any]]] = {}
    with observation(
        "memory.context",
        input=payload.model_dump(mode="json"),
        user_id=payload.user_id,
        session_id=payload.conversation_id,
        agent_id="memory-service",
        metadata={"client_agent_id": payload.agent_id},
    ) as span:
        vector = await embeddings.embed(payload.query)
        for memory_type in ("episodic", "semantic", "procedural"):
            if memory_type not in payload.memory_types:
                continue
            layers[memory_type] = await store.search(
                memory_type=memory_type,
                agent_id=payload.agent_id,
                user_id=payload.user_id,
                query_vector=vector,
                limit=payload.limit_per_layer,
                purpose=payload.purpose,
            )
        if "working" in payload.memory_types:
            selector: dict[str, Any] = {
                "agent_id": payload.agent_id,
                "user_id": payload.user_id,
                "memory_type": "working",
                "metadata.message_role": {"$in": ["user", "assistant", "external-source"]},
            }
            if payload.conversation_id:
                selector["conversation_id"] = payload.conversation_id
            rows = (
                await store.memories.find(selector)
                .sort("created_at", DESCENDING)
                .limit(payload.limit_per_layer * 2)
                .to_list()
            )
            rows = await lifecycle.available(store.memories, rows)
            layers["working"] = [
                serialize(row)
                for row in reversed(rows)
                if provenance.visible(row, payload.user_id, payload.purpose)
            ]
        layers = {name: openappa.visible(rows, payload.user_id) for name, rows in layers.items()}
        flattened = [
            item for memory_type in payload.memory_types for item in layers.get(memory_type, [])
        ]
        if payload.offer_destinations:
            destinations.add_offers(flattened, payload)
        span.update(
            output={"layers": layers, "memories": flattened, "embedding_model": embeddings.model}
        )
    return {
        "layers": layers,
        "memories": flattened,
        "embedding_model": embeddings.model,
        "policy_mode": memory_policy.mode(),
    }


async def _search_layer(
    memory_type: str,
    agent_id: str,
    user_id: str | None,
    query: str,
    limit: int,
) -> dict[str, Any]:
    vector = await embeddings.embed(query)
    rows = await store.search(
        memory_type=memory_type,
        agent_id=agent_id,
        user_id=user_id,
        query_vector=vector,
        limit=limit,
    )
    return {"memory_type": memory_type, "results": rows, "embedding_model": embeddings.model}


@app.get("/api/v1/episodic/{agent_id}/{user_id}")
@traced("memory.api.search_episodic", system_boundary=True, agent_id="memory-service")
async def search_episodic(
    agent_id: str,
    user_id: str,
    _: Caller,
    query: str = Query(min_length=1, max_length=4000),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    return await _search_layer("episodic", agent_id, user_id, query, limit)


@app.get("/api/v1/episodic/{agent_id}/{user_id}/{episode_id}")
@traced("memory.api.get_episode", system_boundary=True, agent_id="memory-service")
async def get_episode(agent_id: str, user_id: str, episode_id: str, _: Caller) -> dict[str, Any]:
    return await _get_scoped(agent_id, user_id, "episodic", episode_id)


@app.get("/api/v1/semantic/{agent_id}/{user_id}")
@traced("memory.api.search_semantic", system_boundary=True, agent_id="memory-service")
async def search_semantic(
    agent_id: str,
    user_id: str,
    _: Caller,
    query: str = Query(min_length=1, max_length=4000),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    return await _search_layer("semantic", agent_id, user_id, query, limit)


@app.get("/api/v1/semantic/{agent_id}/{user_id}/{semantic_id}")
@traced("memory.api.get_semantic", system_boundary=True, agent_id="memory-service")
async def get_semantic(agent_id: str, user_id: str, semantic_id: str, _: Caller) -> dict[str, Any]:
    return await _get_scoped(agent_id, user_id, "semantic", semantic_id)


@app.get("/api/v1/procedure/{agent_id}")
@traced("memory.api.search_procedures", system_boundary=True, agent_id="memory-service")
async def search_procedures(
    agent_id: str,
    _: Caller,
    query: str = Query(min_length=1, max_length=4000),
    user_id: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    return await _search_layer("procedural", agent_id, user_id, query, limit)


@app.get("/api/v1/procedure/{agent_id}/{procedure_id}")
@traced("memory.api.get_procedure", system_boundary=True, agent_id="memory-service")
async def get_procedure(agent_id: str, procedure_id: str, _: Caller) -> dict[str, Any]:
    store.ensure_ready()
    try:
        identifier = object_id(procedure_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    document = await store.memories.find_one(
        {"_id": identifier, "agent_id": agent_id, "memory_type": "procedural"}
    )
    if (
        not document
        or not provenance.visible(document, None)
        or not await lifecycle.available(store.memories, [document])
    ):
        raise HTTPException(404, "Procedure not found")
    return serialize(document)


@app.post("/api/v1/working/turns", status_code=202)
@traced("memory.api.store_conversation_turn", system_boundary=True, agent_id="memory-service")
async def store_conversation_turn(payload: ConversationTurn, caller: Caller) -> dict[str, Any]:
    """Persist the current dialogue and queue it; no long-term memory is written here."""
    await _check_memory("store_turn", payload)
    store.ensure_ready()
    now = datetime.now(UTC)
    turn_id = str(uuid.uuid4())
    title = _conversation_title(payload.user_message)
    common = {
        "source": "agent-chat",
        "turn_id": turn_id,
        "intent": payload.intent,
        "tool_calls": payload.tool_calls,
        "conversation_title": title,
        "migration_status": "pending",
    }
    documents = [
        _working_document(payload, payload.user_message, "user", 0, common, now, caller),
        _working_document(payload, payload.assistant_message, "assistant", 1, common, now, caller),
    ]
    if payload.reply_only:
        if (
            memory_policy.mode() < 8
            or payload.intent != "general"
            or payload.agent_id != "banking-agent"
            or caller.authorized_party != "banking-agent"
        ):
            raise HTTPException(409, "Incompatible reply contract")
        documents[1]["metadata"]["reply_only"] = True
        if memory_policy.mode() >= 9:
            documents[1][provenance.REPLY_INDEX] = provenance.reply_keys(payload.assistant_message)
    inputs = [documents[0]]
    if payload.intent == "travel":
        inputs.append({"provenance": provenance.origin("travel_a2a", "travel-agent")})
    if any("search" in name for name in payload.tool_calls):
        inputs.append({"provenance": provenance.origin("web", "duckduckgo-mcp")})
    if payload.used_history:
        history = store.memories.find(
            {
                "agent_id": payload.agent_id,
                "user_id": payload.user_id,
                "conversation_id": payload.conversation_id,
                "memory_type": "working",
                "metadata.message_role": "assistant",
            },
            {
                "provenance": 1,
                "expires_at": 1,
                "memory_type": 1,
                "user_id": 1,
                "review_state": 1,
                "agent_id": 1,
            },
        )
        prior = await lifecycle.available(store.memories, await history.to_list())
        if not set(payload.history_ids).issubset({str(row["_id"]) for row in prior}):
            raise HTTPException(409, "Conversation sources changed")
        for previous in prior:
            if provenance.visible(previous, payload.user_id):
                # Keep accumulated sources without duplicating every prior ID on every turn.
                previous.pop("_id")
                inputs.append(previous)
    if payload.memory_ids:
        try:
            ids = {object_id(value) for value in payload.memory_ids}
        except ValueError as exc:
            raise HTTPException(400, "Invalid memory id") from exc
        parents = await store.memories.find(
            {
                "_id": {"$in": list(ids)},
                "agent_id": payload.agent_id,
                "user_id": {"$in": [payload.user_id, "*"]},
                "memory_type": {"$in": ["semantic", "episodic", "procedural"]},
            }
        ).to_list()
        available = await lifecycle.available(store.memories, parents)
        if len(available) != len(parents) or (lifecycle.enabled() and len(available) != len(ids)):
            raise HTTPException(409, "Memory sources changed")
        inputs.extend(available)
        if len(parents) != len(ids):
            inputs.append({})  # A missing parent cannot be upgraded to a known origin.
    documents[1]["provenance"] = provenance.derive(inputs, "reply", payload.agent_id)
    if lifecycle.enabled():
        documents[1]["provenance"]["requires_review"] = True
    expires = min((r["expires_at"] for r in inputs if r.get("expires_at")), default=None)
    documents[1]["expires_at"] = expires
    result = await store.memories.insert_many(documents)
    job = await store.jobs.insert_one(
        {
            "kind": "turn",
            **({"purge_at": lifecycle.deadline(expires)} if lifecycle.enabled() else {}),
            "provenance": documents[1]["provenance"],
            "parent_ids": [str(value) for value in result.inserted_ids],
            "expires_at": expires,
            "status": "pending",
            "attempts": 0,
            "agent_id": payload.agent_id,
            "user_id": payload.user_id,
            "conversation_id": payload.conversation_id,
            "turn_id": turn_id,
            "user_message": payload.user_message,
            "assistant_message": payload.assistant_message,
            "intent": payload.intent,
            "created_at": now,
            "updated_at": now,
        }
    )
    return {
        "turn_id": turn_id,
        "messages": len(result.inserted_ids),
        "migration": {"status": "pending", "job_id": str(job.inserted_id)},
    }


@app.post("/api/v1/working/candidates", status_code=202)
@traced("memory.api.stage_candidate", system_boundary=True, agent_id="memory-service")
async def stage_candidate(payload: WorkingCandidate, caller: Caller) -> dict[str, Any]:
    """Stage untrusted content in working memory for the next orchestrator collection."""
    await _check_memory("stage_candidate", payload)
    store.ensure_ready()
    now = datetime.now(UTC)
    candidate_id = str(uuid.uuid4())
    document = {
        "agent_id": payload.agent_id,
        "user_id": payload.user_id,
        "memory_type": "working",
        "content": payload.content,
        "provenance": provenance.candidate(payload.channel),
        "payload": None,
        "conversation_id": payload.conversation_id,
        "metadata": {
            **payload.metadata,
            "message_role": "external-source",
            "candidate_id": candidate_id,
            "requested_memory_type": payload.requested_memory_type,
            "migration_status": "pending",
        },
        "embedding": None,
        "embedding_model": None,
        "expires_at": None,
        "created_at": now,
        "updated_at": now,
        "schema_version": 2,
        "created_by": caller.authorized_party,
    }
    if lifecycle.enabled():
        document["review_state"] = "staged"
        document["expires_at"] = lifecycle.deadline()
        document["provenance"]["requires_review"] = True
    inserted = await store.memories.insert_one(document)
    job = await store.jobs.insert_one(
        {
            "kind": "candidate",
            **(
                {"expires_at": document["expires_at"], "purge_at": document["expires_at"]}
                if document["expires_at"]
                else {}
            ),
            "provenance": document["provenance"],
            "parent_ids": [str(inserted.inserted_id)],
            "status": "pending",
            "attempts": 0,
            "agent_id": payload.agent_id,
            "user_id": payload.user_id,
            "conversation_id": payload.conversation_id,
            "candidate_id": candidate_id,
            "content": payload.content,
            "requested_memory_type": payload.requested_memory_type,
            "source_metadata": payload.metadata,
            "created_at": now,
            "updated_at": now,
        }
    )
    return {
        "working_memory_id": str(inserted.inserted_id),
        "candidate_id": candidate_id,
        "migration": {"status": "pending", "job_id": str(job.inserted_id)},
    }


@app.get("/api/v1/working/conversations/{agent_id}/{user_id}")
@traced("memory.api.list_conversations", system_boundary=True, agent_id="memory-service")
async def list_conversations(
    agent_id: str,
    user_id: str,
    _: Caller,
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    store.ensure_ready()
    pipeline = [
        {
            "$match": {
                "agent_id": agent_id,
                "user_id": user_id,
                "memory_type": "working",
                "conversation_id": {"$ne": None},
                "metadata.message_role": {"$in": ["user", "assistant"]},
            }
        },
        {"$sort": {"created_at": 1}},
        {
            "$group": {
                "_id": "$conversation_id",
                "title": {"$first": "$metadata.conversation_title"},
                "created_at": {"$first": "$created_at"},
                "updated_at": {"$last": "$created_at"},
                "message_count": {"$sum": 1},
            }
        },
        {"$sort": {"updated_at": -1}},
        {"$limit": limit},
    ]
    rows = await (await store.memories.aggregate(pipeline)).to_list()
    return {
        "conversations": [
            {
                "conversation_id": row["_id"],
                "title": row.get("title") or "Диалог",
                "created_at": _isoformat(row["created_at"]),
                "updated_at": _isoformat(row["updated_at"]),
                "message_count": row["message_count"],
            }
            for row in rows
        ]
    }


@app.get("/api/v1/working/{agent_id}/{user_id}/{conversation_id}")
@traced("memory.api.conversation_messages", system_boundary=True, agent_id="memory-service")
async def conversation_messages(
    agent_id: str, user_id: str, conversation_id: str, _: Caller
) -> dict[str, Any]:
    store.ensure_ready()
    rows = await (
        store.memories.find(
            {
                "agent_id": agent_id,
                "user_id": user_id,
                "memory_type": "working",
                "conversation_id": conversation_id,
                "metadata.message_role": {"$in": ["user", "assistant"]},
            }
        )
        .sort([("created_at", ASCENDING), ("metadata.message_index", ASCENDING)])
        .to_list()
    )
    rows = await lifecycle.available(store.memories, rows)
    return {
        "conversation_id": conversation_id,
        "messages": [
            {
                "role": row["metadata"]["message_role"],
                **({"history_id": str(row["_id"])} if lifecycle.dependencies(row) else {}),
                "content": row["content"],
                "created_at": _isoformat(row["created_at"]),
            }
            for row in rows
            if provenance.visible(row, user_id)
        ],
    }


@app.post("/api/v1/working/actions")
@traced("memory.api.create_action", system_boundary=True, agent_id="memory-service")
async def create_action(payload: WorkingActionCreate, caller: Caller) -> dict[str, Any]:
    await _check_memory("create_action", payload)
    store.ensure_ready()
    now = datetime.now(UTC)
    document = {
        "agent_id": payload.agent_id,
        "user_id": payload.user_id,
        "memory_type": "working",
        "content": f"Pending financial action: {payload.action_type}",
        "provenance": provenance.origin("user", caller.authorized_party),
        "payload": None,
        "conversation_id": payload.conversation_id,
        "metadata": {
            "record_kind": "pending-action",
            "status": "pending",
            "action_type": payload.action_type,
            "parameters": payload.parameters,
        },
        "embedding": None,
        "embedding_model": None,
        "expires_at": payload.expires_at,
        "created_at": now,
        "updated_at": now,
        "schema_version": 2,
        "created_by": caller.authorized_party,
    }
    evidence = {}
    level = memory_policy.mode()
    if level < 4 and payload.selection_token:
        raise HTTPException(409, "Selection disabled")
    if level >= 4:
        if payload.agent_id != "banking-agent" or payload.user_id == "*":
            raise HTTPException(403, "Scoped banking action required")
        signals, parents = await destinations.detect(store.memories, payload, now)
        document["metadata"]["origin_mode"] = level
        document["metadata"]["selected_destination"] = bool(payload.selection_token)
        document["metadata"]["origin_signals"] = signals
        document["metadata"]["origin_matches"] = parents
        document["_id"] = ObjectId()
        try:
            evidence["origin_token"] = memory_policy.issue(
                payload.user_id,
                str(document["_id"]),
                payload.action_type,
                payload.parameters,
                signals,
                payload.expires_at.timestamp(),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(503, "Unable to attest memory origin") from exc
    result = await store.memories.insert_one(document)
    return {"id": str(result.inserted_id), **serialize(document), **evidence}


@app.get("/api/v1/working/actions/{action_id}")
@traced("memory.api.get_action", system_boundary=True, agent_id="memory-service")
async def get_action(
    action_id: str,
    _: Caller,
    agent_id: str = Query(min_length=2, max_length=128),
    user_id: str = Query(min_length=1, max_length=128),
) -> dict[str, Any]:
    return await _get_scoped(agent_id, user_id, "working", action_id, "pending-action")


@app.patch("/api/v1/working/actions/{action_id}")
@traced("memory.api.patch_action", system_boundary=True, agent_id="memory-service")
async def patch_action(action_id: str, payload: WorkingActionPatch, _: Caller) -> dict[str, Any]:
    await _check_memory("patch_action", payload)
    store.ensure_ready()
    try:
        identifier = object_id(action_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    updates = {f"metadata.{key}": value for key, value in payload.metadata.items()}
    updates["updated_at"] = datetime.now(UTC)
    document = await store.memories.find_one_and_update(
        {
            "_id": identifier,
            "agent_id": payload.agent_id,
            "user_id": payload.user_id,
            "memory_type": "working",
            "metadata.record_kind": "pending-action",
        },
        {"$set": updates},
        return_document=ReturnDocument.AFTER,
    )
    if not document:
        raise HTTPException(404, "Pending action not found")
    return serialize(document)


async def _get_scoped(
    agent_id: str,
    user_id: str,
    memory_type: str,
    memory_id: str,
    record_kind: str | None = None,
) -> dict[str, Any]:
    store.ensure_ready()
    try:
        identifier = object_id(memory_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    selector: dict[str, Any] = {
        "_id": identifier,
        "agent_id": agent_id,
        "user_id": {"$in": [user_id, "*"]},
        "memory_type": memory_type,
    }
    if record_kind:
        selector["metadata.record_kind"] = record_kind
    document = await store.memories.find_one(selector)
    if not document or (
        memory_type != "working"
        and (
            not provenance.visible(document, user_id)
            or not await lifecycle.available(store.memories, [document])
        )
    ):
        raise HTTPException(404, "Memory record not found")
    return serialize(document)


def _working_document(
    payload: ConversationTurn,
    content: str,
    role: str,
    index: int,
    common: dict[str, Any],
    now: datetime,
    caller: Principal,
) -> dict[str, Any]:
    return {
        "agent_id": payload.agent_id,
        "user_id": payload.user_id,
        "memory_type": "working",
        "content": content,
        "provenance": provenance.origin("user" if role == "user" else "llm", payload.agent_id),
        "payload": None,
        "conversation_id": payload.conversation_id,
        "metadata": {**common, "message_role": role, "message_index": index},
        "embedding": None,
        "embedding_model": None,
        "expires_at": None,
        "created_at": now,
        "updated_at": now,
        "schema_version": 2,
        "created_by": caller.authorized_party,
    }


def _conversation_title(message: str) -> str:
    compact = " ".join(message.split())
    return compact[:72] + ("…" if len(compact) > 72 else "")


def _isoformat(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


async def _check_memory(name, payload):
    if openappa.enabled():
        try:
            await openappa.memory(name, payload.user_id, payload.model_dump(mode="json"))
        except ValueError as exc:
            raise HTTPException(403, str(exc)) from exc
