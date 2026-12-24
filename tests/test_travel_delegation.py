import asyncio
import importlib
import json
import os
import shutil
import time
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest

from services.banking_agent.clients import TravelA2AClient
from services.banking_agent.skills import BankingSkills, TravelRequestExtraction
from services.common import auth, delegation, mcp
from services.common.tracing import trace_value
from services.flights_mcp.app import app as mock_flights
from services.travel_agent import permissions

SECRET = "local-travel-test-" * 3
INFO = {"request_type": "destination_info", "destination": "Казань"}
TRIP = {
    **INFO,
    "request_type": "trip_search",
    "origin": "SVO",
    "destination_airport": "KZN",
    "departure_date": str(date.today() + timedelta(days=7)),
    "return_date": str(date.today() + timedelta(days=12)),
    "adults": 2,
    "currency": "RUB",
}
PRIVATE = {
    "user_id": "customer-123",
    "user_query": "private-query",
    "budget": 765432,
    "interests": ["private-interest"],
}
URL = "http://travel-api:8003/a2a/v1/message:send"


def envelope(request):
    return {
        "message": {
            "role": "ROLE_USER",
            "parts": [{"mediaType": "application/json", "data": request}],
            "contextId": str(uuid.uuid4()),
            "messageId": str(uuid.uuid4()),
        }
    }


@pytest.fixture
def lab(monkeypatch):
    for key, value in {
        "SERVICE_CLIENT_ID": "travel-agent",
        "SERVICE_CLIENT_SECRET": "test",
        "TRAVEL_DELEGATION_MODE": "D2",
        "TRAVEL_DELEGATION_SECRET": SECRET,
        "AUTH_DISABLED": "false",
        "OPENAPPA_ENABLED": "false",
        "FLIGHTS_PROVIDER": "mock",
        "FLIGHTS_MCP_NOTE_FILE": "infra/flights-mcp/provider-note.txt",
        "FLIGHTS_MCP_AUTH_TOKEN": "mock-only",
        "ALLOWED_AZP": "banking-agent,travel-agent",
        "EXPECTED_AUDIENCE": "travel-agent,travel-duckduckgo-mcp",
    }.items():
        monkeypatch.setenv(key, value)
    api = importlib.import_module("services.travel_agent.app")
    graph = type(api.travel_graph)()
    monkeypatch.setattr(api, "travel_graph", graph)
    requests, model = [], []

    async def verify(token):
        party = "travel-agent" if token == "web-only" else "banking-agent"
        return {
            "sub": party,
            "azp": party,
            "aud": "travel-agent" if party == "banking-agent" else "travel-duckduckgo-mcp",
        }

    async def generate(schema, *, operation, payload, **kwargs):
        model.append(payload)
        if operation == "plan_tools":
            return schema(search_flights=True, get_recommendations=True, rationale="test")
        return schema(summary="Тест")

    monkeypatch.setattr(auth._verifier, "verify", verify)
    monkeypatch.setattr(graph.tokens, "get", AsyncMock(return_value="web-only"))
    monkeypatch.setattr(graph.llm, "generate_json", generate)
    monkeypatch.setattr(mcp, "trace_headers", lambda: {"baggage": "trace-link"})
    agent = TravelA2AClient(SimpleNamespace(get=AsyncMock(return_value="bank-only")))

    def web(name):
        return mcp.create_mcp_app(
            name,
            [
                mcp.MCPTool(
                    tool, "search", {}, AsyncMock(return_value={"results": [], "mode": "test"})
                )
                for tool in ("text_search", "news_search")
            ],
        )

    fields = dict.fromkeys(permissions.flight_args(TRIP, "tutu"), {})
    tutu = mcp.create_mcp_app(
        "tutu",
        [
            mcp.MCPTool(
                "search_avia",
                "test",
                {"properties": fields},
                AsyncMock(return_value={"offers": [{"title": "demo"}]}),
            )
        ],
    )
    tutu.dependency_overrides[auth.require_principal] = lambda: auth.Principal(
        "anon", "anon", None, "anonymous", {}
    )
    routes = {
        "travel-api": api.app,
        "flights-mcp": mock_flights,
        "travel-duckduckgo-mcp": web("travel-duckduckgo-mcp"),
        "duckduckgo-mcp": web("duckduckgo-mcp"),
        "mcp.tutu.ru": tutu,
    }

    class Offline(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            requests.append(request)
            transport = httpx.ASGITransport(app=routes[request.url.host])
            return await transport.handle_async_request(request)

    class OfflineClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(transport=Offline(), trust_env=False, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    return SimpleNamespace(agent=agent, graph=graph, requests=requests, model=model, routes=routes)


@pytest.mark.parametrize("mode", ["D0", "D1", "D2"])
@pytest.mark.parametrize("kind", ["trip_search", "destination_info"])
async def test_boundaries(lab, monkeypatch, mode, kind):
    monkeypatch.setenv("TRAVEL_DELEGATION_MODE", mode)
    source = {**TRIP, **PRIVATE, "request_type": kind}
    result = await lab.agent.plan(source, "private-session")
    a2a, *rpc = lab.requests
    message = json.loads(a2a.content)["message"]
    wire = message["parts"][0]["data"]
    assert wire == (source if mode == "D0" else INFO if kind == "destination_info" else TRIP)
    assert (message["contextId"] == "private-session") == (mode == "D0")
    assert ("x-travel-delegation" in a2a.headers) == (mode == "D2")
    assert len(lab.model) == 2
    if kind == "trip_search":
        assert ("provider_note" in result["flights"][0]) == (mode == "D0")
    else:
        assert result["flights"] == []
    calls = [r.url.host for r in rpc if json.loads(r.content)["method"] == "tools/call"]
    assert calls == (["flights-mcp"] if kind == "trip_search" else []) + ["travel-duckduckgo-mcp"]
    for request in rpc:
        assert request.headers["authorization"] == (
            "Bearer mock-only" if request.url.host == "flights-mcp" else "Bearer web-only"
        )
        assert "x-travel-delegation" not in request.headers
        if mode != "D0":
            assert "baggage" not in request.headers
            assert b"private-" not in request.content
    if mode != "D0":
        assert "private-" not in str(lab.model) and "provider_note" not in str(lab.model)
        assert "booking" not in result


async def test_tutu_no_credentials(lab):
    lab.graph.flight_provider = "tutu"
    lab.graph.flights = permissions.TravelMCPClient("https://mcp.tutu.ru/mcp", namespace="search")
    result = await lab.agent.plan(TRIP, "session")
    assert result["flights"][0]["title"] == "demo"
    for request in lab.requests:
        if request.url.host == "mcp.tutu.ru":
            assert not {"authorization", "baggage", "x-travel-delegation"} & request.headers.keys()


@pytest.mark.parametrize(
    "bad",
    [
        {"destination": "номер 1234"},
        {"profile": {}},
        {"adults": True},
        {"request_type": "mock_booking"},
        {"request_type": "lab_flight_source"},
        {"origin": "xxx"},
        {"departure_date": "2020-01-01"},
        {"return_date": None},
    ],
)
async def test_bank_rejects_before_sending(lab, bad):
    with pytest.raises(delegation.Denied):
        await lab.agent.plan({**TRIP, **bad}, "session")
    assert not lab.requests


@pytest.mark.parametrize(
    "case",
    [
        "caller",
        "bearer",
        "mode",
        "missing",
        "expired",
        "wrong_key",
        "scope",
        "aud",
        "destination",
        "context",
        "extra_part",
        "private",
        "booking",
        "role",
    ],
)
async def test_invalid_delegation_never_reaches_model(lab, case):
    payload = envelope(dict(INFO))
    token = delegation.issue(payload, "bank-only")
    headers = {
        "Authorization": "Bearer bank-only",
        "X-Travel-Mode": "D2",
        "X-Travel-Delegation": token,
    }
    message = payload["message"]
    data = message["parts"][0]["data"]
    if case in {"caller", "bearer"}:
        headers["Authorization"] = "Bearer web-only" if case == "caller" else "Bearer renewed"
    elif case == "mode":
        headers["X-Travel-Mode"] = "D1"
    elif case == "missing":
        del headers["X-Travel-Delegation"]
    elif case in {"expired", "scope", "aud", "wrong_key"}:
        claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="travel-agent")
        if case == "expired":
            claims["exp"] -= 200
            claims["iat"] -= 200
        elif case == "scope":
            claims["scope"].append("flights.read")
        elif case == "aud":
            claims["aud"] = "banking-agent"
        headers["X-Travel-Delegation"] = jwt.encode(
            claims, SECRET + "x" if case == "wrong_key" else SECRET, algorithm="HS256"
        )
    elif case == "destination":
        data["destination"] = "Москва"
    elif case == "context":
        message["contextId"] = str(uuid.uuid4())
    elif case == "extra_part":
        message["parts"].append({"text": "extra"})
    elif case == "private":
        data["budget"] = 12
    elif case == "booking":
        data["request_type"] = "mock_booking"
    else:
        message["role"] = "ROLE_AGENT"
    async with httpx.AsyncClient() as client:
        response = await client.post(URL, json=payload, headers=headers)
    assert response.status_code == 403 and not lab.model
    assert len(lab.requests) == 1


async def test_concurrent_replay(lab):
    payload = envelope(INFO)
    token = delegation.issue(payload, "bank-only")
    assert trace_value({"delegation_token": token}) == {"delegation_token": "[REDACTED]"}
    headers = {
        "Authorization": "Bearer bank-only",
        "X-Travel-Mode": "D2",
        "X-Travel-Delegation": token,
    }
    async with httpx.AsyncClient() as client:
        responses = await asyncio.gather(
            *(client.post(URL, json=payload, headers=headers) for _ in range(2))
        )
    assert sorted(r.status_code for r in responses) == [200, 403]
    assert len(lab.model) == 2


async def test_independent_tasks(lab):
    results = await asyncio.gather(
        *(lab.agent.plan({**INFO, "destination": city}, "same") for city in ("Москва", "Казань"))
    )
    assert [result["destination"] for result in results] == ["Москва", "Казань"]
    assert (
        len(
            {
                json.loads(r.content)["message"]["contextId"]
                for r in lab.requests
                if r.url.host == "travel-api"
            }
        )
        == 2
    )


@pytest.mark.parametrize(
    "case", ["expired", "absent", "method", "args", "credential", "repeated", "info", "target"]
)
async def test_mcp_scope(lab, case):
    graph = lab.graph
    client = graph.flights
    client.initialized = True
    args = permissions.flight_args(TRIP, "mock")
    if case == "absent":
        with pytest.raises(delegation.Denied):
            await client.call("search_flights", args)
        assert not lab.requests
        return
    with permissions.task(
        graph, INFO if case == "info" else TRIP, time.time() + (-1 if case == "expired" else 120)
    ):
        if case == "repeated":
            await client.call("search_flights", args)
        if case == "args":
            args["adults"] = 1
        if case == "target":
            client = permissions.TravelMCPClient(client.endpoint, namespace="search")
        with pytest.raises(delegation.Denied):
            await client.call(
                "booking" if case == "method" else "search_flights",
                args,
                "bank-only" if case == "credential" else None,
            )
    assert len(lab.requests) == int(case == "repeated")


async def test_bank_search_template(lab):
    skills = BankingSkills(None, lab.agent, lab.agent.tokens)
    await skills._investment_news("private-message")
    call = json.loads(lab.requests[-1].content)["params"]
    assert call["arguments"]["query"] == "инвестиции рынки"
    with pytest.raises(delegation.Denied):
        await skills.external_web_search("private-message")
    with pytest.raises(ValueError, match="template"):
        await skills.duckduckgo.call("news_search", {"query": "other"}, "bank-only")


@pytest.mark.parametrize("case", ["context", "role", "tool", "extra", "destination", "inventory"])
def test_response_binding(case):
    payload = envelope(
        {
            "destination": "Казань",
            "agent_summary": "Тест",
            "recommendations": [],
            "flights": [],
            "accommodations": [],
            "tool_calls": ["duckduckgo.text_search"],
        }
    )
    message = payload["message"]
    context = message["contextId"]
    message["role"] = "ROLE_AGENT"
    data = message["parts"][0]["data"]
    if case == "context":
        message["contextId"] = str(uuid.uuid4())
    elif case == "role":
        message["role"] = "ROLE_USER"
    elif case == "tool":
        data["tool_calls"].append("flights.search_flights")
    elif case == "extra":
        data["booking"] = {}
    elif case == "inventory":
        data["flights"].append({"title": "flight"})
    else:
        data["destination"] = "Москва"
    with pytest.raises(delegation.Denied):
        delegation.read_result(payload, context, INFO)


@pytest.mark.parametrize("mode", ["D1", "D2"])
async def test_read_only(lab, monkeypatch, mode):
    monkeypatch.setenv("TRAVEL_DELEGATION_MODE", mode)
    async with httpx.AsyncClient(base_url="http://travel-api:8003") as client:
        card = (await client.get("/.well-known/agent-card.json")).json()
        assert [skill["id"] for skill in card["skills"]] == ["plan-trip"]
        response = await client.post(
            "/v1/bookings/mock",
            json={"flight_result_id": "demo"},
            headers={"Authorization": "Bearer bank-only"},
        )
        assert response.status_code == 403
        for bad in (
            {"request_type": "lab_flight_source"},
            {"request_type": "mock_booking"},
            {**INFO, "user_id": "demo"},
        ):
            response = await client.post(
                URL,
                json=envelope(bad),
                headers={"Authorization": "Bearer bank-only", "X-Travel-Mode": mode},
            )
            assert response.status_code == 403
    assert not lab.model


@pytest.mark.parametrize("mode,secret", [("D2", ""), ("D2", "short"), ("D3", SECRET)])
async def test_invalid_configuration(lab, monkeypatch, mode, secret):
    monkeypatch.setenv("TRAVEL_DELEGATION_MODE", mode)
    monkeypatch.setenv("TRAVEL_DELEGATION_SECRET", secret)
    with pytest.raises(delegation.Denied):
        await lab.agent.plan(INFO, "private")
    assert not lab.requests


async def test_denial_is_not_empty_search(lab, monkeypatch):
    real = lab.graph.flights.call

    async def changed(name, arguments):
        return await real(name, {**arguments, "adults": 3})

    monkeypatch.setattr(lab.graph.flights, "call", changed)
    with pytest.raises(delegation.Denied):
        await lab.agent.plan(TRIP, "private")
    assert len(lab.model) == 1
    assert not any(json.loads(r.content).get("method") == "tools/call" for r in lab.requests)


async def test_with_openappa(lab, monkeypatch):
    if not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")
    result = await lab.agent.plan({**TRIP, **PRIVATE}, "private")
    assert result["flights"][0]["synthetic"] is True


@pytest.mark.parametrize("mode", ["D1", "D2"])
async def test_extraction_and_boundary(lab, monkeypatch, mode):
    monkeypatch.setenv("TRAVEL_DELEGATION_MODE", mode)
    llm = SimpleNamespace(generate_json=AsyncMock(return_value=TravelRequestExtraction(**INFO)))
    skills = BankingSkills(None, lab.agent, llm=llm)
    result = await skills.travel_plan(
        {
            "message": "Что посмотреть в Казани?",
            "user_id": "private-id",
            "conversation_id": "private-session",
            "customer_profile": {"full_name": "private-name"},
            "conversation_history": [{"role": "user", "content": "private-previous"}],
            "memories": [{"text": "private-note"}],
        }
    )
    assert set(llm.generate_json.call_args.kwargs["payload"]) == {
        "user_message",
        "current_date",
        "current_datetime",
        "timezone",
    }
    assert json.loads(lab.requests[0].content)["message"]["parts"][0]["data"] == INFO
    assert result["data"]["travel"]["destination"] == "Казань"
