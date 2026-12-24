"""Source labels created by the host, independent of free-form metadata and LLM output."""

import re
from datetime import UTC, datetime

from services.common.memory_policy import mode
from services.common.openappa import digest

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
    result = origin(
        "llm",
        agent,
        types=types,
        agents=agents,
        trust=trust,
        purposes=purposes,
        parents=[str(row["_id"]) for row in rows if "_id" in row],
        steps=[*steps, step],
    )
    # Keep long-term ancestors across reply, queued promotion and synthesis.
    dependencies = {key for source in sources for key in source.get("dependency_ids", [])}
    dependencies.update(
        str(row["_id"])
        for row in rows
        if "_id" in row
        and row.get("memory_type") in ("episodic", "semantic", "procedural")
        and row.get("user_id") != "*"
        and "review_state" in row
    )
    if dependencies:
        result["dependency_ids"] = sorted(dependencies)
    if dependencies or any(source.get("requires_review") for source in sources):
        result["requires_review"] = True
    return result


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
    if "review_state" in row:
        if row["review_state"] != "approved":
            return False
        level = max(level, 3)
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


REPLY_INDEX = "reply_numbers_v1"
GENERAL_REPLIES = {
    "memory_type": "working",
    "metadata.message_role": "assistant",
    "metadata.intent": "general",
}


def _compact_numbers(text):
    return re.sub(r"(?<=\d)[ \u00a0\u202f-]+(?=\d)", "", text)


def reply_keys(text):
    # Include both spellings. Only all-decimal account fields use the compact text.
    numbers = set(re.findall(r"\d+", text))
    numbers.update(re.findall(r"\d+", _compact_numbers(text)))
    return sorted(digest(number) for number in numbers) or ["empty"]


def reply_filter(action, parameters):
    key = "to_account" if action == "transfer" else "account_reference"
    value = parameters.get(key)
    numbers = re.findall(r"\d+", value) if isinstance(value, str) else []
    if not numbers:
        return {}
    # Missing keys include legacy replies whose raw context was visible to clients.
    return {REPLY_INDEX: {"$in": [None, digest(max(numbers, key=len))]}}


def matches_displayed_destination(text, action, parameters):
    """Also recognise digit groups in the display of an account number."""
    key = "to_account" if action == "transfer" else "account_reference"
    value = parameters.get(key)
    if not isinstance(value, str) or not value.isdecimal():
        return matches_destination(text, action, parameters)
    compact = _compact_numbers(text)
    return matches_destination(compact, action, parameters)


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
