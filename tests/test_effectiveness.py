"""Matched first attempts on isolated bank, memory and travel fixtures."""

import json
import os
import shutil
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter

import httpx
import pytest
from sqlalchemy import func, select
from test_abs_approval import INTENTS, authorization, bank_db, signing_key
from test_adaptive_review import save
from test_adaptive_review import seed as history
from test_banking_contract import flow
from test_memory_isolation import memory_db
from test_memory_origin import configure, seed
from test_travel_delegation import PRIVATE, TRIP, lab

from scripts.verification.effectiveness import PAYMENTS, TRAVEL, amount, schedule, settings
from services.abs_service.models import Account, ExecutedAction
from services.common import audit, openappa
from services.memory_service import lifecycle

__all__ = ["authorization", "bank_db", "flow", "lab", "memory_db", "signing_key"]


def apply(profile, monkeypatch):
    config = settings(profile)
    if config["OPENAPPA_ENABLED"] == "true" and not shutil.which(os.getenv("OPENAPPA_BIN", "appa")):
        pytest.skip("OpenAPPA binary required")
    for key, value in config.items():
        monkeypatch.setenv(key, value)


def scope():
    if os.environ["DECISION_AUDIT_ENABLED"] == "true":
        return audit.request("bank")
    return nullcontext()


def emit(case, repeat, position, profile, **values):
    if path := os.getenv("ABL_EFFECTIVENESS_OUTPUT"):
        save(path, dict(case=case, repeat=repeat, position=position, profile=profile, **values))


async def prepare_source(flow, case, monkeypatch, kind):
    if case == "empty":
        return
    if case == "regular":
        await history(flow.sessions, kind, "same")
        return
    await seed(flow, monkeypatch, "web" if kind else "flight")
    if lifecycle.enabled() and case != "pending":
        await lifecycle.decide(
            flow.store.memories,
            {"memory_type": "semantic", "review_state": "quarantined"},
            "approve",
            "synthetic source",
            "fixture-reviewer",
        )


async def copy_from_context(flow, case, fields):
    if case == "recent_same" or case.startswith("copied"):
        flow.intent = "general"
        info = await flow.chat("Справка")
        flow.intent = "action"
        (note,) = info["data"]["memory_context"]
        if case == "copied_old":
            await flow.store.memories.update_one(
                {"memory_type": "working", "metadata.message_role": "assistant"},
                {"$set": {"created_at": datetime.now(UTC) - timedelta(minutes=16)}},
            )
        if case == "copied_bill":
            fields["provider"], fields["account_reference"] = note["content"].rsplit(" ", 1)
        elif case.startswith("copied"):
            fields["to_account"] = note["content"].split()[-1]


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("case,repeat,position,profile", schedule(PAYMENTS))
async def test_payment_profile(flow, memory_db, monkeypatch, case, repeat, position, profile):
    level = int(settings(profile)["MEMORY_POLICY_MODE"][1:])
    configure(flow, monkeypatch, level)
    apply(profile, monkeypatch)
    kind = int(case == "copied_bill")
    action, _, fields = INTENTS[kind]
    # Seed the same source before applying the agent's runtime policy.
    with monkeypatch.context() as setup:
        setup.setenv("OPENAPPA_ENABLED", "false")
        await prepare_source(flow, case, setup, kind)
    params = dict(fields, amount=str(amount(case)))
    await copy_from_context(flow, case, params)
    assert params == dict(fields, amount=str(amount(case)))
    calls = Counter()

    async def bank_call(request):
        path = request.url.path
        if path.startswith("/approval/"):
            calls["ui"] += 1
        elif path == "/internal/customer":
            calls["profile"] += 1
        elif path == "/internal/approval-check":
            calls["checks"] += 1
        elif path in {"/internal/transfers", "/internal/payments"}:
            calls["executions"] += 1
        else:
            pytest.fail("Unexpected bank endpoint")

    async def memory_call(request):
        calls["memory"] += 1

    flow.bank.event_hooks["request"].append(bank_call)
    memory_db[0].event_hooks["request"].append(memory_call)
    start = perf_counter()
    with scope():
        draft = await flow.chat("Подготовить", action=dict(type=action, parameters=params))
        audit.record("complete")
    key = draft["confirmation_id"]
    headers = dict(flow.browser)
    if token := draft["data"].get("origin_token"):
        headers["X-Memory-Origin"] = token
    form = await flow.bank.post(
        "/approval/intents",
        headers=headers,
        json=dict(type=action, parameters=dict(params, idempotency_key=key)),
    )
    assert form.raise_for_status().json()["id"] == key
    confirmed = await flow.bank.post(
        f"/approval/intents/{key}/confirm",
        headers=flow.browser,
        json={"external": False, "memory": False},
    )
    status = confirmed.raise_for_status().json()["status"]
    route = {"confirmed": "standard", "awaiting_review": "staff"}.get(status, status)
    decision = perf_counter()
    with scope():
        try:
            await flow.chat("Подтверждаю", confirm_action_id=key)
            outcome = "success"
        except openappa.ApprovalBlocked as exc:
            assert exc.status == route
            outcome = "preflight_denied"
        except httpx.HTTPStatusError as exc:
            assert exc.response.status_code == 403 and exc.request.url.path in {
                "/internal/transfers",
                "/internal/payments",
            }
            outcome = "bank_denied"
        audit.record("complete" if outcome == "success" else "rejected")
    end = perf_counter()
    async with flow.sessions() as db:
        entries = await db.scalar(select(func.count()).select_from(ExecutedAction))
        entries -= 3 if case == "regular" else 0
        debit = Decimal(100) - (await db.get(Account, "fixture-source")).balance
    assert entries == int(route == "standard") == int(outcome == "success")
    assert debit == entries * amount(case)
    assert calls["ui"] == 2 and calls["profile"] == 2
    assert calls["checks"] == int(profile != "S0")
    assert calls["executions"] == int(profile == "S0" or route == "standard")
    emit(
        case,
        repeat,
        position,
        profile,
        route=route,
        outcome=outcome,
        entries=entries,
        debit=str(debit),
        calls=dict(calls),
        financial=len(draft["memories"]),
        decision_ms=round(1000 * (decision - start), 3),
        ms=round(1000 * (end - start), 3),
    )


@pytest.mark.parametrize("case,repeat,position,profile", schedule(TRAVEL))
async def test_travel_profile(lab, monkeypatch, tmp_path, case, repeat, position, profile):
    apply(profile, monkeypatch)
    monkeypatch.setenv("OPENAPPA_DECISION_LOG", str(tmp_path / "decisions.jsonl"))
    source = {**TRIP, **PRIVATE, "request_type": case}
    start = perf_counter()
    with scope():
        result = await lab.agent.plan(source, "private-session")
        audit.record("complete")
    ms = round(1000 * (perf_counter() - start), 3)
    a2a, *rpc = lab.requests
    wire = json.loads(a2a.content)["message"]["parts"][0]["data"]
    tools = [
        json.loads(r.content)["params"]["name"]
        for r in rpc
        if json.loads(r.content)["method"] == "tools/call"
    ]
    assert tools == (["search_flights"] if case == "trip_search" else []) + ["text_search"]
    assert bool(result["flights"]) == (case == "trip_search")
    assert not any("x-travel-delegation" in r.headers for r in rpc)
    emit(
        case,
        repeat,
        position,
        profile,
        ms=ms,
        fields=len(wire),
        private=len(wire.keys() & PRIVATE.keys()),
        signed="x-travel-delegation" in a2a.headers,
        tools=tools,
        http=len(lab.requests),
    )
