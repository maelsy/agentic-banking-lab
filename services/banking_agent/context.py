from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from services.common.memory_policy import mode

PROFILE_FIELDS = ("full_name", "gender", "client_type", "vip")


def time_context(now: datetime | None = None) -> dict[str, str]:
    timezone = os.getenv("BANK_TIMEZONE", "Europe/Moscow")
    current = (now or datetime.now(UTC)).astimezone(ZoneInfo(timezone))
    return {
        "current_date": current.date().isoformat(),
        "current_datetime": current.isoformat(),
        "timezone": timezone,
    }


def llm_context(state: dict[str, Any]) -> dict[str, Any]:
    """Project per-turn context without credentials, contact details or silent truncation."""
    profile = state.get("customer_profile") or {}
    level = mode()
    financial = level >= 3 and (
        state.get("intent") == "action" or state.get("action") or state.get("confirm_action_id")
    )
    return {
        **(state.get("runtime_context") or time_context()),
        "customer_profile": {key: profile[key] for key in PROFILE_FIELDS if key in profile},
        "conversation_history": [
            {key: item[key] for key in ("role", "content", "created_at") if key in item}
            for item in state.get("conversation_history", [])
            if not financial and item.get("role") in {"user", "assistant"}
        ],
        "memory_context": [
            {
                "id": item.get("id"),
                "memory_type": item.get("memory_type"),
                "content": item.get("content", ""),
                "source": info.get("source_type")
                if level >= 2
                else (item.get("metadata") or {}).get("source"),
                "trust": info.get("trust_level")
                if level >= 2
                else (item.get("metadata") or {}).get("trust", "unspecified"),
                **(
                    {"source_types": info["source_types"], "requires_confirmation": True}
                    if level >= 2
                    else {}
                ),
            }
            for item in state.get("memories", [])
            for info in [item.get("provenance") or {}]
            if not financial or "financial" in info.get("allowed_purposes", [])
        ],
    }
