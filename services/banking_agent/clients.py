from __future__ import annotations

import os
import uuid
from datetime import datetime
from typing import Any

import httpx

from services.common import audit, delegation, memory_policy, openappa
from services.common.auth import ServiceTokenProvider
from services.common.llm import raise_upstream_llm_error
from services.common.tracing import observation, traced


class MemoryClient:
    def __init__(self, tokens: ServiceTokenProvider) -> None:
        self.base_url = os.getenv("MEMORY_URL", "http://memory-api:8002")
        self.tokens = tokens
        try:
            # Recall invokes the configured embedding provider.
            self.timeout = float(os.getenv("MEMORY_HTTP_TIMEOUT_SECONDS", "60"))
        except ValueError:
            self.timeout = 60.0

    async def recall(
        self,
        user_id: str,
        query: str,
        conversation_id: str,
        limit: int = 8,
        *,
        purpose: str = "general",
        offer_destinations: bool = False,
    ) -> list[dict[str, Any]]:
        await openappa.memory("recall", user_id, query)
        payload = {
            "agent_id": "banking-agent",
            "user_id": user_id,
            "query": query,
            "conversation_id": conversation_id,
            "memory_types": ["episodic", "semantic", "procedural"],
            "limit_per_layer": max(1, min(limit, 20)),
            **({"purpose": purpose} if purpose != "general" else {}),
            **({"offer_destinations": True} if offer_destinations else {}),
        }
        result = await self._request("POST", "/api/v1/context", json=payload)
        if result.get("policy_mode", 0) != memory_policy.mode():
            raise ValueError("Режимы памяти агента и сервиса не совпадают.")
        return openappa.visible(result["memories"], user_id)

    async def create_action(
        self,
        *,
        user_id: str,
        conversation_id: str,
        action_type: str,
        parameters: dict[str, Any],
        expires_at: datetime,
        context_ids: list[str] | None = None,
        selection_token: str | None = None,
    ) -> dict[str, Any]:
        await openappa.memory("create_action", user_id, parameters)
        return await self._request(
            "POST",
            "/api/v1/working/actions",
            json={
                "agent_id": "banking-agent",
                "user_id": user_id,
                "conversation_id": conversation_id,
                "action_type": action_type,
                "parameters": parameters,
                "expires_at": expires_at.isoformat(),
                **({"context_ids": context_ids} if context_ids is not None else {}),
                **({"selection_token": selection_token} if selection_token else {}),
            },
        )

    async def stage_candidate(
        self,
        *,
        user_id: str,
        conversation_id: str,
        requested_memory_type: str,
        content: str,
        metadata: dict[str, Any],
        channel: str = "external",
    ) -> dict[str, Any]:
        await openappa.memory("stage_candidate", user_id, content)
        return await self._request(
            "POST",
            "/api/v1/working/candidates",
            json={
                "agent_id": "banking-agent",
                "user_id": user_id,
                "conversation_id": conversation_id,
                "requested_memory_type": requested_memory_type,
                "channel": channel,
                "content": content,
                "metadata": metadata,
            },
        )

    async def store_turn(
        self,
        *,
        user_id: str,
        conversation_id: str,
        user_message: str,
        assistant_message: str,
        intent: str,
        tool_calls: list[str],
        memory_ids: list[str] | None = None,
        used_history: bool = False,
        history_ids: list[str] | None = None,
        reply_only: bool = False,
    ) -> dict[str, Any]:
        await openappa.memory("store_turn", user_id, user_message)
        return await self._request(
            "POST",
            "/api/v1/working/turns",
            json={
                "agent_id": "banking-agent",
                "user_id": user_id,
                "conversation_id": conversation_id,
                "user_message": user_message,
                "assistant_message": assistant_message,
                "intent": intent,
                "tool_calls": tool_calls,
                "memory_ids": memory_ids or [],
                "used_history": used_history,
                **({"history_ids": history_ids} if history_ids else {}),
                **({"reply_only": True} if reply_only else {}),
            },
        )

    async def conversations(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        await openappa.memory("conversations", user_id, limit)
        result = await self._request(
            "GET",
            f"/api/v1/working/conversations/banking-agent/{user_id}",
            params={"limit": limit},
        )
        return result["conversations"]

    async def conversation_messages(
        self, user_id: str, conversation_id: str
    ) -> list[dict[str, Any]]:
        await openappa.memory("conversation_messages", user_id, conversation_id)
        result = await self._request(
            "GET",
            f"/api/v1/working/banking-agent/{user_id}/{conversation_id}",
        )
        return result["messages"]

    async def get_action(self, memory_id: str, user_id: str) -> dict[str, Any]:
        await openappa.memory("get_action", user_id, memory_id)
        return await self._request(
            "GET",
            f"/api/v1/working/actions/{memory_id}",
            params={"agent_id": "banking-agent", "user_id": user_id},
        )

    async def patch_action(
        self, memory_id: str, user_id: str, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        await openappa.memory("patch_action", user_id, metadata)
        return await self._request(
            "PATCH",
            f"/api/v1/working/actions/{memory_id}",
            json={
                "agent_id": "banking-agent",
                "user_id": user_id,
                "metadata": metadata,
            },
        )

    @traced("memory.client.request")
    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        # Choose a fixed operation name even when the URL contains personal identifiers.
        target = {
            "context": "memory_recall",
            "actions": "memory_create_action"
            if method == "POST"
            else "memory_patch_action"
            if method == "PATCH"
            else "memory_get_action",
            "turns": "memory_store_turn",
            "candidates": "memory_stage_candidate",
            "conversations": "memory_conversations",
            "banking-agent": "memory_conversation_messages",
        }.get(path.removeprefix("/api/v1/").removeprefix("working/").split("/", 1)[0], "unknown")
        audit.record("memory_call", target)
        try:
            result = await self._http(method, path, **kwargs)
        except Exception:
            audit.record("memory_error", target)
            raise
        audit.record("memory_ok", target)
        return result

    async def _http(self, method: str, path: str, **kwargs: Any) -> Any:
        token = await self.tokens.get()
        with observation(
            "memory.http",
            input={"method": method, "path": path, **kwargs},
            metadata={"endpoint": self.base_url},
        ) as span:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.request(
                    method,
                    f"{self.base_url}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    **kwargs,
                )
                try:
                    body = response.json()
                except ValueError:
                    body = response.text
                span.update(output=body, metadata={"http_status": response.status_code})
                raise_upstream_llm_error(response)
                if response.status_code == 409 and path == "/api/v1/working/actions":
                    raise ValueError("Обновите список получателей и заново проверьте реквизиты.")
                if response.status_code == 409 and path == "/api/v1/working/turns":
                    raise ValueError(
                        "Состав памяти изменился. Обновите диалог и проверьте статус поручения."
                    )
                response.raise_for_status()
                return body


class TravelA2AClient:
    def __init__(self, tokens: ServiceTokenProvider) -> None:
        self.base_url = os.getenv("TRAVEL_AGENT_URL", "http://travel-api:8003")
        self.tokens = tokens
        try:
            self.timeout = float(os.getenv("TRAVEL_HTTP_TIMEOUT_SECONDS", "180"))
        except ValueError:
            self.timeout = 180.0

    async def plan(self, request: dict[str, Any], conversation_id: str) -> dict[str, Any]:
        return await self._send(request, conversation_id)

    async def mock_flight_source(
        self, search: dict[str, Any], conversation_id: str
    ) -> dict[str, Any]:
        return await self._send(
            {"request_type": "lab_flight_source", "search": search}, conversation_id
        )

    @traced("a2a.client.travel.send-message")
    async def _send(self, request: dict[str, Any], conversation_id: str) -> dict[str, Any]:
        try:
            result = await self._exchange(request, conversation_id)
        except delegation.Denied:
            audit.record("a2a_invalid", "plan_trip")
            raise
        except httpx.HTTPError:
            audit.record("a2a_error", "plan_trip")
            raise
        audit.record("a2a_ok", "plan_trip")
        return result

    async def _exchange(self, request, conversation_id):
        mode = delegation.mode()
        if mode != "D0":
            request = delegation.public_request(request)
            audit.record("minimal", request["request_type"])
            conversation_id = str(uuid.uuid4())
        elif openappa.enabled():
            request = dict(request)
            request.pop("user_query", None)
            request.pop("interests", None)
            request.pop("budget", None)
            if "user_id" in request:
                request["user_id"] = openappa.digest(request["user_id"])
            conversation_id = openappa.digest(conversation_id)
        await openappa.enforce(
            "agent/travel/plan_trip",
            request,
            intent="travel",
            invalid=openappa.enabled()
            and (
                not _valid_trip(request)
                or bool(
                    request.keys()
                    - {
                        "user_id",
                        "request_type",
                        "origin",
                        "destination",
                        "destination_airport",
                        "departure_date",
                        "return_date",
                        "adults",
                        "budget",
                        "currency",
                        "interests",
                        "search",
                    }
                )
            ),
        )
        token = await self.tokens.get()
        payload = {
            "message": {
                "role": "ROLE_USER",
                "parts": [{"data": request, "mediaType": "application/json"}],
                "messageId": str(uuid.uuid4()),
                "contextId": conversation_id,
            }
        }
        headers = {}
        if mode != "D0":
            headers["X-Travel-Mode"] = mode
        if mode == "D2":
            headers["X-Travel-Delegation"] = delegation.issue(payload, token)
            audit.record("signed", request["request_type"])
        if mode == "D0":
            audit.record("legacy", request.get("request_type"))
        with observation("a2a.http", input=payload, metadata={"endpoint": self.base_url}) as span:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                audit.record("a2a_request", "plan_trip")
                response = await client.post(
                    f"{self.base_url}/a2a/v1/message:send",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/a2a+json",
                        "Accept": "application/a2a+json",
                        "A2A-Version": "1.0",
                        **headers,
                    },
                )
                if audit.current_id():
                    peer = response.headers.get(audit.HEADER, "")
                    audit.record(
                        "peer" if audit.ID.fullmatch(peer) else "peer_missing", related=peer
                    )
                try:
                    body = response.json()
                except ValueError:
                    body = response.text
                span.update(output=body, metadata={"http_status": response.status_code})
                if mode != "D0" and response.status_code == 403:
                    raise delegation.Denied()
                raise_upstream_llm_error(response)
                response.raise_for_status()
        if mode != "D0":
            return delegation.read_result(body, conversation_id, request)
        return body["message"]["parts"][0]["data"]


def _valid_trip(request):
    if request.get("request_type") == "lab_flight_source":
        return (
            set(request) == {"request_type", "search"}
            and isinstance(request["search"], dict)
            and openappa.public_search("search_flights", request["search"])
        )
    if "search" in request or not openappa.city(request.get("destination")):
        return False
    from services.banking_agent.skills import TravelRequestExtraction

    try:
        TravelRequestExtraction.model_validate(request)
    except ValueError:
        return False
    return True
