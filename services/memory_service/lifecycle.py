"""Publication and dependency checks shared by the two memory services."""

import os
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from fastapi import HTTPException
from pymongo import ReturnDocument

from services.memory_service import provenance

LONG_TERM = ("episodic", "semantic", "procedural")


def enabled() -> bool:
    value = os.getenv("MEMORY_QUARANTINE_ENABLED", "false").lower()
    if value not in ("true", "false"):
        raise ValueError("Invalid MEMORY_QUARANTINE_ENABLED")
    return value == "true"


def deadline(expiry=None):
    seconds = int(os.getenv("MEMORY_QUARANTINE_TTL_SECONDS", "86400"))
    if seconds <= 0:
        raise ValueError("MEMORY_QUARANTINE_TTL_SECONDS must be positive")
    limit = datetime.now(UTC) + timedelta(seconds=seconds)
    if expiry is None:
        return limit
    return min(limit, expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC))


def initialize(document):
    info = document["provenance"]
    if not (enabled() or info.get("requires_review")):
        return
    if info.get("source_type") == "directory":
        return
    if info.get("source_type") == "operator":
        document["review_state"] = "approved"
    else:
        document["review_state"] = "quarantined"
        document["expires_at"] = deadline(document["expires_at"])


def published(row):
    if not provenance.active(row):
        return False
    if "review_state" in row:
        return row["review_state"] == "approved"
    if enabled():
        if row.get("memory_type") in LONG_TERM:
            # A legacy model output has no verifiable publication decision.
            return (row.get("provenance") or {}).get("source_type") in ("operator", "directory")
        if row.get("metadata", {}).get("message_role") == "external-source":
            return False
    return True


def dependencies(row):
    return (row.get("provenance") or {}).get("dependency_ids", [])


async def with_live_sources(memories, rows):
    """Batch-check the full ancestry, including after a concurrent or interrupted cascade."""
    ids = {key for row in rows for key in dependencies(row) if ObjectId.is_valid(key)}
    if not ids:
        return [row for row in rows if not dependencies(row)]
    parents = memories.find(
        {"_id": {"$in": [ObjectId(key) for key in ids]}, "memory_type": {"$in": LONG_TERM}},
        {
            "user_id": 1,
            "agent_id": 1,
            "memory_type": 1,
            "review_state": 1,
            "expires_at": 1,
            "provenance.source_type": 1,
        },
    )
    live = {
        (str(row["_id"]), row["agent_id"], row["user_id"])
        async for row in parents
        if published(row)
    }
    return [
        row
        for row in rows
        if all((key, row["agent_id"], row["user_id"]) in live for key in dependencies(row))
    ]


async def available(memories, rows):
    return await with_live_sources(memories, [row for row in rows if published(row)])


async def decide(memories, scope, decision, reason, actor):
    before, after = {
        "approve": ("quarantined", "approved"),
        "reject": ("quarantined", "rejected"),
        "revoke": ("approved", "revoked"),
    }[decision]
    current = await memories.find_one(scope)
    if not current:
        raise HTTPException(404, "Memory not found")
    if decision == "approve":
        info = current.get("provenance") or {}
        if (
            current["memory_type"] == "procedural"
            or not provenance.TRUST.get(info.get("trust_level"))
            or "general" not in info.get("allowed_purposes", [])
            or current["user_id"] == "*"
        ):
            raise HTTPException(409, "This source cannot be published")
        if not await with_live_sources(memories, [current]):
            raise HTTPException(409, "Source no longer available")
    now = datetime.now(UTC)
    event = {"decision": decision, "at": now.isoformat(), "actor": actor, "reason": reason}
    record = await memories.find_one_and_update(
        {
            **scope,
            "review_state": before,
            "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
        },
        {"$set": {"review_state": after, "updated_at": now}, "$push": {"review_log": event}},
        return_document=ReturnDocument.AFTER,
    )
    if not record:
        raise HTTPException(409, "Expired record or incompatible review state")
    key = str(record["_id"])
    affected = 0
    if decision == "revoke":
        result = await memories.update_many(
            {
                "agent_id": record["agent_id"],
                "user_id": record["user_id"],
                "provenance.dependency_ids": key,
                "review_state": {"$nin": ["revoked", "rejected"]},
            },
            {
                "$set": {"review_state": "revoked", "updated_at": now},
                "$push": {"review_log": {**event, "source_id": key}},
            },
        )
        affected = result.modified_count
    return {"id": key, "review_state": after, "affected_descendants": affected}
