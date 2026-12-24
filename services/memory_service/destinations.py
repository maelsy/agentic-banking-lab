"""Compare a scoped offer, financial context and evidence from general replies."""

from datetime import timedelta

import jwt
from bson import ObjectId
from fastapi import HTTPException

from services.common import memory_policy
from services.memory_service import lifecycle, provenance
from services.memory_service.core import object_id


def destination(row, owner):
    info = row.get("provenance") or {}
    if (
        row["user_id"] == owner != "*"
        and row["memory_type"] == "episodic"
        and info.get("source_type") == "operator"
        and info.get("trust_level") == "curated"
        and provenance.visible(row, owner, "financial")
    ):
        return (row.get("payload") or {}).get("destination")
    return None


def add_offers(rows, request):
    if memory_policy.mode() < 4 or request.purpose != "financial" or not request.conversation_id:
        raise HTTPException(409, "A financial conversation is required")
    for row in rows:
        if fields := destination(row, request.user_id):
            try:
                token = memory_policy.offer(
                    request.user_id, request.conversation_id, row["id"], fields
                )
            except ValueError as exc:
                raise HTTPException(503, "Recipient signing unavailable") from exc
            row["offer"] = {"destination": fields, "selection_token": token}


def target(request):
    params = request.parameters
    if request.action_type == "transfer":
        return {"to_account": params.get("to_account")}
    if request.action_type == "service_payment":
        return {key: params.get(key) for key in ("provider", "account_reference")}
    return None


async def reply_sources(memories, request, now, level):
    created = {"$lte": now}
    if level == 7:
        created["$gt"] = now - timedelta(minutes=15)
    turns = _active_matches(
        memories,
        {
            "agent_id": request.agent_id,
            "user_id": request.user_id,
            "conversation_id": request.conversation_id,
            "memory_type": "working",
            "metadata.message_role": "assistant",
            "metadata.intent": "general",
            "created_at": created,
        },
        {
            "provenance.parent_ids": 1,
            "provenance.dependency_ids": 1,
            "expires_at": 1,
            "user_id": 1,
            "agent_id": 1,
            "review_state": 1,
            **({"content": 1, "metadata.reply_only": 1} if level == 8 else {}),
        },
    )
    ids = set()
    async for turn in turns:
        # Older clients could read all retrieved records in data.memory_context.
        # Only a bank-marked reply permits narrowing the evidence to its text.
        reply_only = level == 8 and turn.get("metadata", {}).get("reply_only") is True
        if reply_only and not provenance.matches_displayed_destination(
            turn["content"], request.action_type, request.parameters
        ):
            continue
        sources = turn.get("provenance", {}).get("parent_ids", [])
        if reply_only:
            sources = [*sources, *lifecycle.dependencies(turn)]
        ids.update(ObjectId(value) for value in sources if ObjectId.is_valid(value))
    return ids


async def _active_matches(memories, scope, projection):
    cursor = memories.find(scope, projection)
    while batch := await cursor.to_list(length=100):
        for row in await lifecycle.available(memories, batch):
            yield row


async def detect(memories, request, now):
    level = memory_policy.mode()
    owner = request.user_id
    fields = target(request)
    scope = {
        "agent_id": request.agent_id,
        "user_id": owner,
        "memory_type": {"$in": ["semantic", "episodic", "procedural"]},
        "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
    }
    selected = None
    ids = set()
    try:
        if request.selection_token:
            selected = object_id(
                memory_policy.selected_record(
                    request.selection_token, owner, request.conversation_id, fields
                )
            )
            ids.add(selected)
        if level == 5:
            if request.context_ids is None:
                raise ValueError("Missing financial context")
            ids.update(object_id(value) for value in request.context_ids)
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise HTTPException(409, "Invalid selection or context") from exc
    if level in (7, 8) and fields:
        ids.update(await reply_sources(memories, request, now, level))
    if level != 4:
        scope["_id"] = {"$in": list(ids)}
    parents = []
    external = False
    projection = dict(
        content=1,
        provenance=1,
        user_id=1,
        memory_type=1,
        payload=1,
        expires_at=1,
        agent_id=1,
        review_state=1,
    )
    async for row in _active_matches(memories, scope, projection):
        saved = destination(row, owner)
        if row["_id"] == selected:
            if not fields or fields != saved:
                raise HTTPException(409, "Destination changed")
            parents.append(str(selected))
            continue
        if level == 5 and not provenance.visible(row, owner, "financial"):
            continue
        info = row.get("provenance") or {}
        types = set(info.get("source_types") or ["unknown"])
        untrusted = not provenance.TRUST.get(info.get("trust_level")) or bool(
            types & (provenance.EXTERNAL | {"unknown"})
        )
        if level in (7, 8) and (not untrusted or not provenance.visible(row, owner)):
            continue
        matches = (
            provenance.matches_displayed_destination
            if level == 8
            else provenance.matches_destination
        )
        if (fields and fields == saved) or matches(
            row["content"], request.action_type, request.parameters
        ):
            parents.append(str(row["_id"]))
            external |= untrusted
    if selected and str(selected) not in parents:
        raise HTTPException(409, "Destination unavailable")
    return {"memory": bool(parents), "external": external}, parents
