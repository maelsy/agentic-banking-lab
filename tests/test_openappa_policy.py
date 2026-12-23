import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.common import openappa as gate

FORM = "host/bank/approved_form"
VERIFIED = "host/bank/approval_verified"
PAY = "mcp/abs/create_transfer"
READ = "mcp/abs/get_customer_accounts"
SEARCH = "mcp/search/text_search"
RECALL = "host/bank/memory_recall"
TRIP = "agent/travel/plan_trip"


def test_parallel_decisions_remain_complete(tmp_path):
    path = tmp_path / "decisions.jsonl"
    events = [dict(index=i, tool="fixture" * (i + 1)) for i in range(128)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda event: gate._append(path, json.dumps(event)), events))
    written = [json.loads(line) for line in path.read_text("utf8").splitlines()]
    assert sorted(written, key=lambda event: event["index"]) == events


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")
    if not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")


@pytest.mark.parametrize(
    "steps",
    [
        (READ,),
        (SEARCH,),
        (TRIP,),
        (RECALL,),
        (FORM, VERIFIED, PAY),
        (FORM, VERIFIED, "mcp/abs/pay_service"),
        (FORM, VERIFIED, "mcp/abs/buy_investment_product"),
        (READ, RECALL),
        (RECALL, READ),
        (SEARCH, SEARCH),
    ],
)
def test_allow(runtime, steps):
    assert gate.replay(steps)


@pytest.mark.parametrize(
    "steps",
    [
        (PAY,),
        (FORM, PAY),
        (VERIFIED, PAY),
        ("mcp/abs/pay_service",),
        ("mcp/abs/buy_investment_product",),
        (READ, SEARCH),
        (RECALL, SEARCH),
        (TRIP, SEARCH),
        (SEARCH, FORM, VERIFIED, PAY),
        (TRIP, FORM, VERIFIED, PAY),
        ("host/bank/llm_context", FORM, VERIFIED, PAY),
        ("mcp/abs/unknown",),
    ],
)
def test_deny(runtime, steps):
    assert not gate.replay(steps)


async def test_bound_form(runtime, monkeypatch, tmp_path):
    path = tmp_path / "events"
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(path))
    args = {"amount": 10, "memo": "private text"}
    from unittest.mock import AsyncMock

    with gate.turn("owner", "chat"), gate.confirmed_form("create_transfer", args):
        await gate.check_mcp("abs", "create_transfer", args, check=AsyncMock(return_value="ready"))
        with pytest.raises(ValueError):
            await gate.check_mcp("abs", "create_transfer", dict(args, amount=20))
        with pytest.raises(ValueError):
            await gate.memory("recall", "other", "private text")
    raw = path.read_text()
    assert "private text" not in raw and "owner" not in raw
    events = list(map(json.loads, raw.splitlines()))
    assert [e["decision"] for e in events] == ["allow", "deny", "deny"]
    assert len({e["correlation_id"] for e in events}) == 1


async def test_missing_binary(monkeypatch):
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")
    monkeypatch.setenv("OPENAPPA_BIN", "nonexistent-appa-test.exe")
    with pytest.raises(ValueError):
        await gate.enforce(READ, {})


async def test_independent_policy_denial(runtime, monkeypatch, tmp_path):
    """Positive control for attribution. Only the temporary policy is stricter."""
    from unittest.mock import AsyncMock

    from services.common.mcp import MCPClient

    log = tmp_path / "events.jsonl"
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(log))
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "true")
    config = tmp_path / "strict.toml"
    original = gate.CONFIG.read_text(encoding="utf8")
    baseline = 'contains = ["form.checked", "approval.verified"]'
    stricter = 'contains = ["form.checked", "approval.verified", "financial.investment"]'
    assert baseline in original
    config.write_text(original.replace(baseline, stricter, 1), encoding="utf8")
    monkeypatch.setattr(gate, "CONFIG", config)
    args = {"idempotency_key": "control-key"}
    client = MCPClient("http://abs.test/mcp", namespace="abs")
    client._approval_check = AsyncMock(return_value="ready")
    client._initialize = AsyncMock()
    client._request = AsyncMock(return_value={"structuredContent": {"ok": True}})
    with gate.turn("owner", "chat"), gate.confirmed_form("create_transfer", args):
        monkeypatch.setenv("OPENAPPA_ENABLED", "false")
        assert await client.call("create_transfer", args, "fixture") == {"ok": True}
        monkeypatch.setenv("OPENAPPA_ENABLED", "true")
        with pytest.raises(gate.PolicyBlocked):
            await client.call("create_transfer", args, "fixture")
    client._request.assert_awaited_once()
    first, second = map(json.loads, log.read_text(encoding="utf8").splitlines())
    assert first["bank_status"] == second["bank_status"] == "ready"
    assert first["decision"] == "allow" and second["decision"] == "deny"
    assert second["policy_allowed"] is False and second["reason"] == "policy"


async def test_standalone_preflight_binding(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    monkeypatch.setenv("OPENAPPA_ENABLED", "false")
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "true")
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(tmp_path / "events.jsonl"))
    check = AsyncMock(return_value="ready")
    args = {"amount": 10}
    with gate.confirmed_form("create_transfer", args):
        with pytest.raises(gate.PolicyBlocked):
            await gate.check_mcp("abs", "create_transfer", {"amount": 20}, check=check)
        with pytest.raises(gate.PolicyBlocked):
            await gate.check_mcp("unbound", "create_transfer", args, check=check)
    await gate.check_mcp("abs", "get_customer_accounts", {}, check=check)
    check.assert_not_awaited()
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "typo")
    with pytest.raises(ValueError, match="BANK_PREFLIGHT_ENABLED"):
        gate.bank_preflight()


def test_scope(monkeypatch):
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")
    rows = [{"user_id": uid} for uid in ["owner", "other", "*"]]
    rows.append({"user_id": "*", "metadata": {"source": "lab-directory-v1", "trust": "directory"}})
    assert gate.visible(rows, "owner") == [rows[0], rows[-1]]


async def test_preflight_transport(runtime, monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from services.common.auth import Principal, require_principal
    from services.common.mcp import MCPClient

    monkeypatch.setenv("SERVICE_CLIENT_ID", "bank-mcp")
    monkeypatch.setenv("SERVICE_CLIENT_SECRET", "fixture")
    from services.abs_mcp import app as bridge

    client = MCPClient("http://secure.test/mcp", namespace="abs")
    args = {"idempotency_key": "test-key"}
    principal = Principal("a", "a", "owner", "bank-ui", {}, "fixture")
    monkeypatch.setitem(bridge.app.dependency_overrides, require_principal, lambda: principal)
    forward = AsyncMock(return_value={"status": "ready"})
    monkeypatch.setattr(bridge, "abs_request", forward)
    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: factory(transport=httpx.ASGITransport(app=bridge.app), **kwargs),
    )
    assert await client._approval_check("transfer", args, "fixture") == "ready"
    forward.assert_awaited_once_with(
        principal, "POST", "/internal/approval-check", json={"type": "transfer", "parameters": args}
    )


@pytest.mark.parametrize("status", ["hold", "recheck"])
async def test_adaptive_status_blocks_execution(runtime, status, monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from services.common.mcp import MCPClient

    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(tmp_path / "events.jsonl"))
    client = MCPClient("http://secure.test/mcp", namespace="abs")
    client._approval_check = AsyncMock(return_value=status)
    client._initialize = AsyncMock()
    args = {"idempotency_key": "fixture-key"}
    with gate.turn("owner", "chat"), gate.confirmed_form("create_transfer", args):
        with pytest.raises(gate.ApprovalBlocked) as exc:
            await client.call("create_transfer", args, "fixture")
    assert exc.value.status == status
    client._initialize.assert_not_awaited()


async def test_preflight_blocks_before_io(runtime):
    from unittest.mock import AsyncMock

    from services.banking_agent.clients import TravelA2AClient
    from services.common.mcp import MCPClient

    client = MCPClient("http://invalid", namespace="search")
    client._initialize = AsyncMock()
    with pytest.raises(ValueError):
        await client.call(
            "text_search", {"query": "account 123", "region": "ru-ru", "max_results": 8}
        )
    client._initialize.assert_not_awaited()
    tokens = AsyncMock()
    travel = TravelA2AClient(tokens)
    with pytest.raises(ValueError):
        await travel.plan(
            {"request_type": "destination_info", "destination": "Paris", "account": "123"}, "chat"
        )
    tokens.get.assert_not_awaited()


async def test_controlled_routes(runtime):
    from services.banking_agent.graph import BankingGraph

    g = object.__new__(BankingGraph)
    for state, expected in [
        ({"message": "Привет!"}, "general"),
        ({"confirm_action_id": "op", "message": "Привет!"}, "action"),
        ({"travel": {"destination": "Paris"}}, "travel"),
    ]:
        assert await g.classify(state) == {"intent": expected}
        if expected != "travel":
            result = await g.compose_response(dict(state, intent=expected))
            assert result["data"]["response_mode"] == "template"
            assert not result["tool_calls"]


async def test_reduced_trip(runtime, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from services.banking_agent.clients import TravelA2AClient

    response = Mock()
    response.json.return_value = {"message": {"parts": [{"data": {}}]}}
    post = AsyncMock(return_value=response)
    monkeypatch.setattr("httpx.AsyncClient.post", post)
    request = dict(
        request_type="destination_info",
        destination="Paris",
        user_id="owner",
        user_query="secret",
        interests=["personal"],
        budget=10,
    )
    await TravelA2AClient(AsyncMock()).plan(request, "chat")
    sent = post.await_args.kwargs["json"]["message"]
    assert sent["contextId"] == gate.digest("chat")
    assert sent["parts"][0]["data"] == dict(
        request_type="destination_info", destination="Paris", user_id=gate.digest("owner")
    )
