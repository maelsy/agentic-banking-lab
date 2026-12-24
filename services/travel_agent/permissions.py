"""Per-request travel authority. Only verified requests may open a D2 scope."""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock

from services.common import audit, delegation, openappa
from services.common.delegation import Denied
from services.common.mcp import MCPClient

_seen: dict[str, int] = {}
_lock = Lock()


def accept(payload, caller, delegation_token):
    request = delegation.unpack(payload, "ROLE_USER")
    if (
        caller.authorized_party != "banking-agent"
        or not caller.access_token
        or request != delegation.public_request(request)
    ):
        raise Denied()
    audit.record("minimal", request["request_type"])
    if delegation.mode() == "D1":
        if delegation_token is not None:
            raise Denied()
        return request, None
    try:
        expires = delegation.verify(payload, caller.access_token, delegation_token)
    except Denied:
        audit.record("grant_invalid")
        raise
    message_id = payload["message"]["messageId"]
    with _lock:
        now = time.time()
        for key in [key for key, expiry in _seen.items() if expiry <= now]:
            del _seen[key]
        if message_id in _seen:
            audit.record("replay")
            raise Denied()
        if len(_seen) >= 4096 or expires <= now:
            audit.record("capacity" if len(_seen) >= 4096 else "grant_invalid")
            raise Denied()
        _seen[message_id] = expires
    audit.record("grant_ok", request["request_type"])
    return request, expires


def flight_args(request, provider):
    common = {
        "origin": request["origin"],
        "destination": request["destination_airport"],
        "departure_date": request["departure_date"],
        "return_date": request.get("return_date"),
        "adults": request.get("adults", 1),
    }
    if provider == "tutu":
        return {**common, "view": "compact", "page_size": 10}
    return {**common, "currency": str(request.get("currency", "RUB")).lower(), "max_results": 10}


@dataclass
class Grant:
    expires: int
    targets: dict[MCPClient, str]
    web: MCPClient
    web_token: str | None = None


_current: ContextVar[Grant | None] = ContextVar("travel_authority", default=None)


@contextmanager
def task(graph, request, expires):
    if expires is None:
        yield
        return
    web = graph.destination_search
    query = request["destination"] + " достопримечательности что посмотреть культура музеи еда"
    targets = {
        web: openappa.digest(
            {
                "name": "text_search",
                "arguments": {
                    "query": query,
                    "region": "ru-ru",
                    "max_results": 8,
                },
            }
        )
    }
    if request["request_type"] == "trip_search":
        targets[graph.flights] = openappa.digest(
            {
                "name": "search_avia" if graph.flight_provider == "tutu" else "search_flights",
                "arguments": flight_args(request, graph.flight_provider),
            }
        )
    handle = _current.set(Grant(expires, targets, web))
    try:
        yield
    finally:
        targets.clear()
        _current.reset(handle)


def bind_web_token(token):
    grant = _current.get()
    if grant:
        grant.web_token = token


class TravelMCPClient(MCPClient):
    async def _post(self, payload, bearer_token):
        # Check the final RPC after schema adaptation and any waiting for initialization.
        if delegation.mode() == "D2":
            payload = deepcopy(payload)
            grant = _current.get()
            if not grant or time.time() >= grant.expires or self not in grant.targets:
                audit.record("scope")
                raise Denied()
            if self is grant.web:
                if not bearer_token or bearer_token != grant.web_token:
                    audit.record("credential")
                    raise Denied()
            elif bearer_token is not None:
                audit.record("credential")
                raise Denied()
            method = payload["method"]
            if method == "tools/call":
                if openappa.digest(payload["params"]) != grant.targets[self]:
                    audit.record("parameters")
                    raise Denied()
                del grant.targets[self]
                audit.record("scope_ok", payload["params"]["name"])
            elif method not in {"initialize", "notifications/initialized", "tools/list"}:
                raise Denied()
        return await super()._post(payload, bearer_token)
