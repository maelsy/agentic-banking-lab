from __future__ import annotations

import asyncio
import inspect
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder

from services.common import audit, delegation, openappa
from services.common.auth import Principal, require_principal
from services.common.tracing import mcp_parent, observation, trace_headers, traced

ToolHandler = Callable[[dict[str, Any], Principal], Awaitable[Any]]


@dataclass(slots=True)
class MCPTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    annotations: dict[str, Any] = field(default_factory=dict)

    def descriptor(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations:
            item["annotations"] = self.annotations
        return item


def create_mcp_app(server_name: str, tools: list[MCPTool]) -> FastAPI:
    """Create a stateless MCP Streamable HTTP server for the core tool methods."""
    app = FastAPI(title=f"{server_name} MCP", version="0.1.0")
    registry = {tool.name: tool for tool in tools}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": server_name}

    @app.post("/mcp", response_model=None)
    async def mcp_endpoint(
        request: dict[str, Any],
        http_request: Request,
        principal: Principal = Depends(require_principal),
    ) -> dict[str, Any] | Response:
        request_id = request.get("id")
        method = request.get("method")
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": server_name, "version": "0.1.0"},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"tools": [tool.descriptor() for tool in tools]},
            }
        if method != "tools/call":
            return _mcp_error(request_id, -32601, f"Method {method!r} not found")

        params = request.get("params") or {}
        name = params.get("name")
        tool = registry.get(name)
        if tool is None:
            return _mcp_error(request_id, -32602, f"Unknown tool {name!r}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _mcp_error(request_id, -32602, "Tool arguments must be an object")
        search_tool = {"duckduckgo-mcp": "news_search", "travel-duckduckgo-mcp": "text_search"}.get(
            server_name
        )
        if (
            search_tool
            and delegation.mode() != "D0"
            and (name != search_tool or not openappa.public_search(name, arguments))
        ):
            return _mcp_error(request_id, -32602, "Search is outside the permitted template")

        with (
            mcp_parent(http_request.headers),
            observation(
                "mcp.tool.call",
                as_type="tool",
                input={"tool": name, "arguments": _redact(arguments)},
                metadata={"server": server_name, "caller": principal.authorized_party},
                user_id=principal.customer_id,
                agent_id=server_name,
            ) as span,
        ):
            try:
                result = tool.handler(arguments, principal)
                if inspect.isawaitable(result):
                    result = await result
                encoded = jsonable_encoder(result)
                span.update(output=encoded)
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(encoded, ensure_ascii=False)}
                        ],
                        "structuredContent": encoded,
                        "isError": False,
                    },
                }
            except (ValueError, KeyError) as exc:
                span.update(
                    output={"tool": name, "ok": False, "error": str(exc)},
                    level="ERROR",
                    status_message=str(exc),
                )
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }

    return app


def _mcp_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _redact(value: dict[str, Any]) -> dict[str, Any]:
    secret_names = {"token", "authorization", "password", "card_number", "cvv"}
    return {
        key: "[REDACTED]" if key.lower() in secret_names else item for key, item in value.items()
    }


class MCPClient:
    def __init__(
        self,
        endpoint: str,
        timeout: float = 15,
        headers: dict[str, str] | None = None,
        *,
        namespace: str = "unbound",
    ) -> None:
        self.namespace = namespace
        self.endpoint = endpoint
        self.timeout = timeout
        self.headers = headers or {}
        self.session_id: str | None = None
        self.initialized = False
        self._init_lock = asyncio.Lock()
        self._pending_payments: dict[tuple, tuple[asyncio.Task, str | None]] = {}

    @traced("mcp.client.list-tools", as_type="tool")
    async def list_tools(self, bearer_token: str | None = None) -> list[dict[str, Any]]:
        await self._initialize(bearer_token)
        result = await self._request("tools/list", {}, bearer_token)
        return result["tools"]

    async def _approval_check(self, action_type, arguments, bearer_token):
        if not bearer_token or self.namespace != "abs":
            return "unavailable"
        url = httpx.URL(self.endpoint).copy_with(path="/approval-check", query=None)
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(
                url,
                json={"type": action_type, "parameters": arguments},
                headers={"Authorization": f"Bearer {bearer_token}"},
            )
            response.raise_for_status()
            body = response.json()
            return body.get("status") if isinstance(body, dict) else None

    @traced("mcp.client.call", as_type="tool")
    async def call(
        self, name: str, arguments: dict[str, Any], bearer_token: str | None = None
    ) -> Any:
        flow = openappa.FLOW.get()
        if (
            self.namespace == "abs"
            and name in openappa.FINANCIAL
            and os.getenv("BANK_COALESCE_PAYMENTS", "false").lower() == "true"
            and openappa.bank_preflight()
            and bearer_token
            and arguments.get("idempotency_key")
            and flow
            and openappa.FORM.get() == (name, openappa.digest(arguments))
        ):
            # Join identical in-flight calls on this event loop only. Never cache a decision.
            key = (*flow[:2], openappa.digest(bearer_token), openappa.FORM.get())
            task, original = self._pending_payments.get(key, (None, None))
            if task is None or task.done():
                task = asyncio.create_task(self._dispatch(name, deepcopy(arguments), bearer_token))
                entry = (task, audit.current_id())
                self._pending_payments[key] = entry

                def discard(done):
                    if self._pending_payments.get(key) is entry:
                        del self._pending_payments[key]
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(discard)
            else:
                audit.record("joined", name, related=original)
            return deepcopy(await asyncio.shield(task))
        return await self._dispatch(name, arguments, bearer_token)

    async def _dispatch(self, name, arguments, bearer_token):
        await openappa.check_mcp(
            self.namespace,
            name,
            arguments,
            check=lambda kind: self._approval_check(kind, arguments, bearer_token),
        )
        try:
            await self._initialize(bearer_token)
            result = await self._request(
                "tools/call", {"name": name, "arguments": arguments}, bearer_token
            )
        except delegation.Denied:
            audit.record("mcp_denied", name)
            raise
        except Exception:
            audit.record("mcp_error", name)
            raise
        if result.get("isError"):
            audit.record("mcp_error", name)
            text = (result.get("content") or [{}])[0].get("text", "MCP tool failed")
            raise ValueError(text)
        audit.record("mcp_ok", name)
        structured = result.get("structuredContent")
        if structured is not None:
            return structured
        text = (result.get("content") or [{}])[0].get("text")
        if not isinstance(text, str):
            return text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"text": text}

    @traced("mcp.client.rpc")
    async def _request(
        self, method: str, params: dict[str, Any], bearer_token: str | None
    ) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
        response = await self._post(payload, bearer_token)
        response.raise_for_status()
        body = self._decode_response(response)
        if "error" in body:
            raise ValueError(body["error"].get("message", "MCP request failed"))
        return body["result"]

    async def _initialize(self, bearer_token: str | None) -> None:
        if self.initialized:
            return
        async with self._init_lock:
            if self.initialized:
                return
            payload = {
                "jsonrpc": "2.0",
                "id": str(uuid.uuid4()),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "agentic-banking", "version": "0.1.0"},
                },
            }
            response = await self._post(payload, bearer_token)
            response.raise_for_status()
            body = self._decode_response(response)
            if "error" in body:
                raise ValueError(body["error"].get("message", "MCP initialize failed"))
            self.session_id = response.headers.get("mcp-session-id")
            notification = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
            notified = await self._post(notification, bearer_token)
            notified.raise_for_status()
            self.initialized = True

    async def _post(self, payload: dict[str, Any], bearer_token: str | None) -> httpx.Response:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
            **self.headers,
        }
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        with observation("mcp.http", input=payload, metadata={"endpoint": self.endpoint}) as span:
            if self.namespace != "search" or delegation.mode() == "D0":
                headers.update(trace_headers())
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                if payload.get("method") == "tools/call":
                    audit.record("mcp_call", payload["params"]["name"])
                response = await client.post(self.endpoint, json=payload, headers=headers)
            try:
                output = self._decode_response(response)
            except (ValueError, KeyError):
                output = response.text
            span.update(
                output=output,
                metadata={"http_status": response.status_code},
                **({"level": "ERROR"} if response.is_error else {}),
            )
            return response

    @staticmethod
    def _decode_response(response: httpx.Response) -> dict[str, Any]:
        if "text/event-stream" not in response.headers.get("content-type", ""):
            return response.json()
        events = [
            line.removeprefix("data:").strip()
            for line in response.text.splitlines()
            if line.startswith("data:")
        ]
        for event in reversed(events):
            try:
                decoded = json.loads(event)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                return decoded
        raise ValueError("MCP server returned an invalid event stream")
