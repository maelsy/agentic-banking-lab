"""Source labels created by the host, independent of free-form metadata and LLM output."""

import re
from datetime import UTC, datetime

from services.common.memory_policy import mode

EXTERNAL = {"web", "external_mcp", "travel_a2a"}
TRUST = {"unknown": 0, "low": 1, "medium": 2, "curated": 3}


def origin(kind, agent, *, parents=(), steps=(), types=(), agents=(), trust=None, purposes=None):
    curated = kind in ("directory", "operator")
    return {
        "source_type": kind,
        "source_agent": agent,
        "source_types": sorted({kind, *types}),
        "source_agents": sorted({agent, *agents}),
        "trust_level": trust or ("curated" if curated else "medium" if kind == "user" else "low"),
        "verified_at": datetime.now(UTC).isoformat() if kind == "directory" else None,
        "allowed_purposes": sorted(
            purposes
            if purposes is not None
            else ["general", "financial"]
            if curated
            else ["general"]
        ),
        "requires_confirmation": True,
        "parent_ids": sorted(set(parents)),
        "steps": list(steps),
    }


def candidate(source):
    # Unknown candidate channels are external, even when metadata claims directory trust.
    kind, agent = {
        "flights-mcp": ("travel_a2a", "travel-agent"),
        "duckduckgo-mcp": ("web", "duckduckgo-mcp"),
        "user-chat-lab": ("user", "banking-agent"),
    }.get(source, ("external_mcp", "unknown"))
    return origin(kind, agent)


def derive(rows, step, agent="memory-orchestrator"):
    sources = [row.get("provenance") or {} for row in rows]
    types = set()
    agents = set()
    purposes = {"general"}
    trust = "low"
    steps = []
    for source in sources:
        types.update(source.get("source_types", ["unknown"]))
        agents.update(source.get("source_agents", [source.get("source_agent", "unknown")]))
        purposes.intersection_update(source.get("allowed_purposes", []))
        if source.get("trust_level") not in TRUST or source.get("trust_level") == "unknown":
            trust = "unknown"
        for name in source.get("steps", []):
            if name not in steps:
                steps.append(name)
    return origin(
        "llm",
        agent,
        types=types,
        agents=agents,
        trust=trust,
        purposes=purposes,
        parents=[str(row["_id"]) for row in rows if "_id" in row],
        steps=[*steps, step],
    )


def active(row):
    expiry = row.get("expires_at")
    if expiry is None:
        return True
    if isinstance(expiry, str):
        expiry = datetime.fromisoformat(expiry)
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return expiry > datetime.now(UTC)


def visible(row, owner, purpose="general"):
    level = mode()
    if not active(row):
        return False
    if level == 0:
        return True
    info = row.get("provenance") or {}
    shared = row.get("user_id") == "*"
    if shared:
        if info.get("source_type") != "directory":
            return False
    elif not owner or row.get("user_id") != owner:
        return False
    if level >= 2:
        if not TRUST.get(info.get("trust_level")) or not info.get("source_types"):
            return False
        if row["memory_type"] == "procedural" and info["trust_level"] != "curated":
            return False
    return level < 3 or purpose in info.get("allowed_purposes", [])


def matches_destination(text, action, parameters):
    if action == "transfer":
        values = [parameters.get("to_account")]
    elif action == "service_payment":
        values = [parameters.get("provider"), parameters.get("account_reference")]
    else:
        return False
    return all(
        isinstance(value, str)
        and value.strip()
        and re.search(r"(?<!\w)" + re.escape(value.strip()) + r"(?!\w)", text, re.I)
        for value in values
    )
