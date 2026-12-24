"""Exercise HTTP chat, both graphs and MCP transports entirely in process."""

import asyncio
import importlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from test_travel_delegation import INFO, TRIP, lab

from scripts.decision_audit import report
from services.banking_agent.clients import MemoryClient
from services.banking_agent.graph import BankingGraph
from services.banking_agent.skills import BankingSkills
from services.common import audit, auth, mcp, openappa

__all__ = ["lab"]
PRIVATE = "private-999123"
PARAMS = {"from_account": PRIVATE, "to_account": "40817810000000000000", "amount": "17.09"}


def lines(rows):
    return [audit.PREFIX + json.dumps(row) for row in rows]


def evidence(rows, name):
    raw = "\n".join(lines(rows)) + "\n"
    text, status = report(raw.splitlines())
    assert status == 0
    for forbidden in [
        PRIVATE,
        *PARAMS.values(),
        "bank-only",
        "web-only",
        "Казань",
        "SVO",
        "Bearer",
        "eyJ",
    ]:
        assert forbidden not in raw and forbidden not in text
    if folder := os.getenv("ABL_AUDIT_EXAMPLE_DIR"):
        Path(folder, name + ".log").write_text(raw, encoding="utf8")


@pytest.fixture
def chat(lab, monkeypatch):
    monkeypatch.setenv("DECISION_AUDIT_ENABLED", "true")
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M3")
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "true")
    monkeypatch.setenv("ABS_MCP_MODE", "secure")
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "false")
    rows = []
    monkeypatch.setattr(audit, "_write", rows.append)
    api = importlib.import_module("services.banking_agent.app")
    principal = auth.Principal(PRIVATE, PRIVATE, PRIVATE, "bank-ui", {}, PRIVATE)
    monkeypatch.setitem(api.app.dependency_overrides, auth.require_principal, lambda: principal)
    lab.routes["bank"] = api.app
    state = SimpleNamespace(
        rows=rows, bank_status="ready", form_status="pending", calls=[], owner=PRIVATE
    )

    async def memory_api(method, path, **kwargs):
        if path.endswith("/context"):
            return {"policy_mode": 3, "memories": []}
        if path.endswith("/actions"):
            return {"id": PRIVATE}
        if method == "GET" and "/actions/" in path:
            return {
                "agent_id": "banking-agent",
                "user_id": state.owner,
                "conversation_id": PRIVATE,
                "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "metadata": {
                    "status": state.form_status,
                    "result": {"status": "completed", "operation_id": PRIVATE}
                    if state.form_status == "executed"
                    else None,
                    "parameters": PARAMS,
                    "action_type": "transfer",
                },
            }
        return {"messages": []}

    async def bank_tool(arguments, caller):
        state.calls.append(arguments)
        return {"status": "completed", "operation_id": PRIVATE}

    async def check(*args):
        return state.bank_status

    async def model(schema, *, operation, **kwargs):
        if operation == "route_intent":
            return schema(intent="accounts", rationale=PRIVATE)
        return schema(message=PRIVATE)

    server = mcp.create_mcp_app(
        "abs-mcp",
        [
            mcp.MCPTool("get_customer_info", "test", {}, AsyncMock(return_value={"id": PRIVATE})),
            mcp.MCPTool("create_transfer", "test", {}, bank_tool),
            mcp.MCPTool("get_customer_accounts", "test", {}, AsyncMock(return_value=[])),
        ],
    )
    server.dependency_overrides[auth.require_principal] = lambda: principal
    lab.routes["abs-mcp"] = server
    memory = MemoryClient(lab.agent.tokens)
    memory._http = memory_api
    skills = BankingSkills(memory, lab.agent)
    skills.mcp._approval_check = check
    state.skills = skills
    monkeypatch.setattr(
        api, "banking_graph", BankingGraph(memory, skills, SimpleNamespace(generate_json=model))
    )

    async def post(**fields):
        async with httpx.AsyncClient() as client:
            return await client.post(
                "http://bank/v1/chat",
                json={"message": PRIVATE, "conversation_id": PRIVATE, **fields},
                headers={"Authorization": "Bearer " + PRIVATE, audit.HEADER: PRIVATE},
            )

    state.post = post
    return state


@pytest.mark.parametrize("mode", ["D0", "D1", "D2"])
@pytest.mark.parametrize("request_type", ["destination_info", "trip_search"])
async def test_whole_chain(chat, lab, monkeypatch, mode, request_type):
    monkeypatch.setenv("TRAVEL_DELEGATION_MODE", mode)
    response = await chat.post(travel=TRIP if request_type == "trip_search" else INFO)
    assert response.status_code == 200
    root = response.headers[audit.HEADER]
    assert audit.ID.fullmatch(root)
    (peer,) = [r["related"] for r in chat.rows if r["rule"] == "peer"]
    assert peer != root
    assert {r["id"] for r in chat.rows} == {root, peer}
    assert all(audit.HEADER not in request.headers for request in lab.requests[1:])
    assert all(root.encode() not in request.content for request in lab.requests[1:])
    text, status = report(reversed(lines(chat.rows)), root)
    assert status == 0 and peer in text and "route_form" in text
    assert ("grant_ok" in text) == (mode == "D2")
    assert ("info_only" in text) == (request_type == "destination_info")
    tools = [r["target"] for r in chat.rows if r["rule"] == "mcp_call"]
    assert tools == ["get_customer_info"] + (
        ["search_flights"] if request_type == "trip_search" else []
    ) + ["text_search"]
    if mode == "D2":
        evidence(chat.rows, request_type)


@pytest.mark.parametrize(
    "status",
    [
        "ready",
        "replay",
        "staff",
        "hold",
        "changed",
        "recheck",
        "confirmation",
        "unavailable",
        "unknown",
    ],
)
async def test_payment_decisions(chat, status):
    chat.bank_status = status
    response = await chat.post(confirm_action_id=PRIVATE)
    allowed = status in {"ready", "replay"}
    assert response.status_code == (200 if allowed else 409)
    assert len(chat.calls) == int(allowed)
    text, code = report(lines(chat.rows), response.headers[audit.HEADER])
    assert code == 0 and "form_ok" in text and "financial_context" in text
    reason = "bank_" + ("unavailable" if status == "unknown" else status)
    assert reason in text
    steps = [r["rule"] for r in chat.rows if r["target"] == "create_transfer"]
    assert ("mcp_call" in steps) == allowed
    if allowed:
        assert steps.index(reason) < steps.index("mcp_call") < steps.index("mcp_ok")
    if status in {"staff", "ready"}:
        evidence(chat.rows, "payment-" + status)


@pytest.mark.parametrize("case", ["draft", "executed", "not_pending", "owner", "form_invalid"])
async def test_no_dispatch(chat, case):
    args = {"confirm_action_id": PRIVATE}
    if case in {"draft", "form_invalid"}:
        args = {"action": {"type": "transfer", "parameters": PARAMS if case == "draft" else {}}}
    elif case == "owner":
        chat.owner = "another"
    else:
        chat.form_status = case
    await chat.post(**args)
    assert case in [row["rule"] for row in chat.rows]
    assert not chat.calls


async def test_disabled_equivalence(chat, monkeypatch):
    with_audit = await chat.post()
    assert any(r["rule"] == "route_model" for r in chat.rows)
    chat.rows.clear()
    monkeypatch.delenv("DECISION_AUDIT_ENABLED")
    without = await chat.post()
    assert with_audit.status_code == without.status_code == 200
    assert without.json() == with_audit.json()
    assert audit.HEADER not in without.headers and not chat.rows


async def test_no_approval_claim_when_both_checks_off(chat, monkeypatch):
    monkeypatch.setenv("BANK_PREFLIGHT_ENABLED", "false")
    response = await chat.post(confirm_action_id=PRIVATE)
    assert response.status_code == 200
    steps = [r["rule"] for r in chat.rows if r["target"] == "create_transfer"]
    assert steps == ["form_ok", "policy_off", "preflight_off", "mcp_call", "mcp_ok"]


async def test_incomplete_and_untrusted_input(chat):
    response = await chat.post(travel=INFO)
    key = response.headers[audit.HEADER]
    rows = [r for r in chat.rows if r["service"] == "bank"]
    assert report(lines(rows), key)[1] == 2
    assert report(lines(chat.rows[1:]), key)[1] == 2
    assert report(lines(chat.rows + [chat.rows[0]]), key)[1] == 2
    assert report(lines(chat.rows), uuid4().hex)[1] == 1
    malformed = [
        PRIVATE,
        audit.PREFIX + "{",
        *lines([{**rows[0], "target": PRIVATE}, {**rows[0], "text": PRIVATE}]),
    ]
    text, code = report([*malformed, *lines(chat.rows)])
    assert code == 2 and PRIVATE not in text


async def test_independent_concurrent_requests(chat):
    one, two = await asyncio.gather(chat.post(travel=INFO), chat.post(confirm_action_id=PRIVATE))
    assert one.headers[audit.HEADER] != two.headers[audit.HEADER]
    travel, status = report(lines(chat.rows), one.headers[audit.HEADER])
    assert status == 0 and "grant_ok" in travel and "create_transfer" not in travel
    bank, status = report(lines(chat.rows), two.headers[audit.HEADER])
    assert status == 0 and "grant_ok" not in bank and "create_transfer" in bank
    assert audit.current_id() is None


async def test_failed_sink_cannot_change_outcome(chat, monkeypatch):
    def flaky(row):
        if row["seq"] == 2:
            raise OSError(PRIVATE)
        chat.rows.append(row)

    monkeypatch.setattr(audit, "_write", flaky)
    result = await chat.post(confirm_action_id=PRIVATE)
    assert result.status_code == 200 and len(chat.calls) == 1
    assert report(lines(chat.rows))[1] == 2


async def test_openappa_correlation(chat, monkeypatch, tmp_path):
    if not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")
    path = tmp_path / "policy.jsonl"
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(path))
    response = await chat.post(travel=TRIP)
    assert response.status_code == 200
    decisions = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    assert {row["correlation_id"] for row in decisions} == {row["id"] for row in chat.rows}
    assert "policy_allow" in {r["rule"] for r in chat.rows}


async def test_lost_reply(chat, monkeypatch):
    real = chat.skills.mcp._request

    async def lost(method, params, token):
        result = await real(method, params, token)
        if params.get("name") == "create_transfer":
            raise httpx.ReadTimeout(PRIVATE)
        return result

    monkeypatch.setattr(chat.skills.mcp, "_request", lost)
    response = await chat.post(confirm_action_id=PRIVATE)
    assert response.status_code == 503 and len(chat.calls) == 1
    steps = [r["rule"] for r in chat.rows if r["target"] == "create_transfer"]
    assert "mcp_error" in steps and "mcp_ok" not in steps
    evidence(chat.rows, "lost-reply")


async def test_joined_payment(chat, monkeypatch):
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", "true")
    started, release = asyncio.Event(), asyncio.Event()

    async def check(*args):
        started.set()
        await release.wait()
        return "ready"

    monkeypatch.setattr(chat.skills.mcp, "_approval_check", check)

    async def pay():
        with audit.request("bank") as run, openappa.turn(PRIVATE, PRIVATE):
            args = {"idempotency_key": PRIVATE}
            with openappa.confirmed_form("create_transfer", args):
                await chat.skills.mcp.call("create_transfer", args, PRIVATE)
            audit.record("complete")
            return run.id

    first = asyncio.create_task(pay())
    await asyncio.wait_for(started.wait(), 5)
    second = asyncio.create_task(pay())
    await asyncio.sleep(0)
    release.set()
    parent, child = await asyncio.gather(first, second)
    text, code = report(lines(chat.rows), child)
    assert code == 0 and "joined" in text and parent in text and len(chat.calls) == 1


def test_unknown_target_and_untrusted_reference(capsys):
    with audit.request("bank"):
        audit.record("joined", PRIVATE, related=PRIVATE)
        audit.record("complete")
    raw = capsys.readouterr().out
    assert PRIVATE not in raw and "unknown" in raw
    assert report(raw.splitlines())[1] == 2


async def test_travel_denial_is_linked(chat, lab, monkeypatch):
    real = lab.graph.flights.call

    async def changed(name, arguments):
        return await real(name, {**arguments, "adults": 4})

    monkeypatch.setattr(lab.graph.flights, "call", changed)
    response = await chat.post(travel=TRIP)
    assert response.status_code == 409
    text, status = report(lines(chat.rows), response.headers[audit.HEADER])
    assert status == 0 and "parameters" in text and "mcp_denied" in text
    assert not any(r["rule"] == "mcp_call" and r["service"] == "travel" for r in chat.rows)
    evidence(chat.rows, "denied-flight")


@pytest.mark.parametrize("reason", ["policy_deny", "runtime"])
async def test_policy_outcome(chat, monkeypatch, reason):
    monkeypatch.setenv("OPENAPPA_ENABLED", "true")

    def replay(steps, **kwargs):
        if steps[-1] == "mcp/abs/create_transfer":
            if reason == "runtime":
                raise OSError(PRIVATE)
            return False
        return True

    monkeypatch.setattr(openappa, "replay", replay)
    response = await chat.post(confirm_action_id=PRIVATE)
    assert response.status_code == 409
    steps = [r["rule"] for r in chat.rows if r["target"] == "create_transfer"]
    assert "bank_ready" in steps and reason in steps and "mcp_call" not in steps
    assert not chat.calls


async def test_memory_failure_is_named(chat, monkeypatch):
    async def failed(method, path, **kwargs):
        if path.endswith("/context"):
            raise httpx.ConnectError(PRIVATE)
        return {"messages": []}

    monkeypatch.setattr(chat.skills.memory, "_http", failed)
    response = await chat.post()
    assert response.status_code == 503
    assert any(r["rule"] == "memory_error" and r["target"] == "memory_recall" for r in chat.rows)
    assert PRIVATE not in str(chat.rows)


async def test_rejected_input_has_reference(chat):
    response = await chat.post(message="")
    assert response.status_code == 422
    text, status = report(lines(chat.rows), response.headers[audit.HEADER])
    assert status == 0 and "[schema]" in text and PRIVATE not in text


async def test_access_refusal(chat, lab, monkeypatch):
    monkeypatch.delitem(lab.routes["bank"].dependency_overrides, auth.require_principal)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            "http://bank/v1/chat", json={"message": PRIVATE, "conversation_id": PRIVATE}
        )
    assert response.status_code == 401
    assert [r["rule"] for r in chat.rows] == ["begin", "access", "rejected"]
    assert PRIVATE not in str(chat.rows)
