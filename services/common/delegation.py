"""Wire contract shared only by the two sides of the travel A2A call."""

import os
import time
from typing import Any
from uuid import UUID

import jwt

from services.common import openappa
from services.common.schemas import MockFlightSearch

LIFETIME = 120
PRIVATE = {"user_id", "user_query", "interests", "budget"}
ROUTE = {"origin", "destination_airport", "departure_date", "return_date", "adults", "currency"}


class Denied(ValueError):
    def __init__(self):
        super().__init__("Запрос выходит за пределы разрешённого поиска путешествий.")


def mode() -> str:
    value = os.getenv("TRAVEL_DELEGATION_MODE", "D0")
    if value not in {"D0", "D1", "D2"}:
        raise Denied()
    return value


def public_request(data: dict[str, Any]) -> dict[str, Any]:
    if data.keys() - PRIVATE - ROUTE - {"request_type", "destination"}:
        raise Denied()
    kind = data.get("request_type")
    city = data.get("destination")
    if not openappa.city(city):
        raise Denied()
    result = {"request_type": kind, "destination": city}
    if kind == "destination_info":
        return result
    if kind != "trip_search" or not data.get("return_date"):
        raise Denied()
    try:
        search = MockFlightSearch.model_validate(
            {
                "origin": data["origin"],
                "destination": data["destination_airport"],
                "departure_date": data["departure_date"],
                "return_date": data["return_date"],
                "adults": data.get("adults", 1),
                "currency": data.get("currency", "RUB"),
            }
        ).model_dump(mode="json", exclude={"max_results"})
    except (KeyError, ValueError) as exc:
        raise Denied() from exc
    search["destination_airport"] = search.pop("destination")
    if any(
        key in data and (type(data[key]) is not type(value) or data[key] != value)
        for key, value in search.items()
    ):
        raise Denied()
    return {**result, **search}


def unpack(payload: Any, role: str) -> dict[str, Any]:
    try:
        message = payload["message"]
        (part,) = message["parts"]
        data = part["data"]
        for key in ("messageId", "contextId"):
            value = message[key]
            if not isinstance(value, str) or str(UUID(value, version=4)) != value:
                raise Denied()
        if (
            set(payload) != {"message"}
            or message["role"] != role
            or set(message) != {"messageId", "contextId", "role", "parts"}
            or not isinstance(data, dict)
            or part != {"data": data, "mediaType": "application/json"}
        ):
            raise Denied()
    except (KeyError, ValueError, TypeError) as exc:
        raise Denied() from exc
    return data


def read_result(payload: Any, context: str, request: dict) -> dict:
    data = unpack(payload, "ROLE_AGENT")
    calls = data.get("tool_calls")
    allowed = {"llm.plan_tools", "llm.rank_search_results", "duckduckgo.text_search"}
    if request["request_type"] == "trip_search":
        allowed.update({"tutu.search_avia", "flights.search_flights"})
    elif data.get("flights"):
        raise Denied()
    if (
        payload["message"]["contextId"] != context
        or data.get("destination") != request["destination"]
        or not isinstance(calls, list)
        or any(not isinstance(c, str) or c not in allowed for c in calls)
        or not isinstance(data.get("agent_summary"), str)
        or not isinstance(data.get("flights"), list)
        or not isinstance(data.get("recommendations"), list)
        or data.keys()
        - {
            "destination",
            "flights",
            "recommendations",
            "agent_summary",
            "agent_cautions",
            "provider_modes",
            "search_errors",
            "flight_search_meta",
            "disclaimer",
            "tool_calls",
            "accommodations",
        }
        or data.get("accommodations") != []
    ):
        raise Denied()
    return data


def _secret() -> str:
    value = os.getenv("TRAVEL_DELEGATION_SECRET", "").strip()
    if len(value) < 32:
        raise Denied()
    return value


def _binding(payload: dict, service_token: str) -> dict:
    message = payload["message"]
    scope = ["places.read"]
    if message["parts"][0]["data"]["request_type"] == "trip_search":
        scope.append("flights.read")
    return {
        "iss": "banking-agent",
        "aud": "travel-agent",
        "jti": message["messageId"],
        "scope": scope,
        "binding": openappa.digest([payload, service_token]),
    }


def issue(payload: dict, service_token: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {**_binding(payload, service_token), "iat": now, "exp": now + LIFETIME},
        _secret(),
        algorithm="HS256",
    )


def verify(payload: dict, service_token: str, delegation_token: str | None) -> int:
    if not delegation_token or not service_token:
        raise Denied()
    try:
        claims = jwt.decode(
            delegation_token,
            _secret(),
            algorithms=["HS256"],
            audience="travel-agent",
            issuer="banking-agent",
            options={"require": ["exp", "iat"]},
        )
    except (jwt.PyJWTError, TypeError, ValueError) as exc:
        raise Denied() from exc
    issued = claims.pop("iat")
    expires = claims.pop("exp")
    if (
        claims != _binding(payload, service_token)
        or type(issued) is not int
        or type(expires) is not int
        or expires != issued + LIFETIME
    ):
        raise Denied()
    return expires
