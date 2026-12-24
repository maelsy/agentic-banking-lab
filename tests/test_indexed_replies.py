"""Stage 17. Paired decisions, provenance controls and isolated detection latency."""

import os
from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

import httpx
import pytest
from test_abs_approval import CUSTOMER, INTENTS, authorization, bank_db, signing_key
from test_adaptive_review import save
from test_banking_contract import flow
from test_destination_path import CHAT, saved
from test_effectiveness import prepare_source
from test_memory_isolation import AGENT, memory_db
from test_memory_origin import configure, measure_order
from test_reply_exposure import ASSISTANT, CASES, reply, setup, signals

from services.memory_service import destinations, lifecycle, provenance

__all__ = ["flow", "bank_db", "memory_db", "authorization", "signing_key"]

SCENARIOS = {
    **CASES,
    "prior": (16, True, "select", "recheck"),
    "prior_large": (16, True, "select", "staff"),
    "prior_bill": (16, True, "select", "recheck"),
    "later": (16, True, "select", "staff"),
    "unused": (16, True, "copy", "staff"),
}
TEMPLATE = {"memory_type": "episodic", "provenance.source_type": "operator"}
SOURCE = {"memory_type": "semantic", "review_state": "approved"}


async def template(flow, monkeypatch, kind=0, prior=True):
    offer = await saved(flow, monkeypatch, kind)
    # Align creation times with the synthetic age of the reply, not the token's TTL.
    now = datetime.now(UTC)
    await flow.store.memories.update_one(SOURCE, {"$set": {"created_at": now - timedelta(hours=2)}})
    if prior:
        stamp = now - timedelta(hours=3)
        await flow.store.memories.update_one(
            TEMPLATE, {"$set": {"created_at": stamp, "updated_at": stamp}}
        )
    return offer


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("manual", [False, True])
async def test_real_creation_order(flow, monkeypatch, manual):
    # No timestamp changes here. The offer predates both source and reply.
    configure(flow, monkeypatch, 10)
    monkeypatch.setenv("MEMORY_QUARANTINE_ENABLED", "true")
    offer = await saved(flow, monkeypatch)
    await prepare_source(flow, "copied", monkeypatch, 0)
    source = await flow.store.memories.find_one(SOURCE)
    await flow.memory.store_turn(
        user_id=CUSTOMER,
        conversation_id=CHAT,
        user_message="Справка",
        assistant_message=source["content"],
        intent="general",
        tool_calls=[],
        memory_ids=[str(source["_id"])],
        reply_only=True,
    )
    assert (await signals(flow))["external"]
    action, _, fields = INTENTS[0]
    params = dict(fields, amount="10")
    form = dict(type=action, parameters=params, selection_token=offer["selection_token"])
    draft = await flow.chat("Подготовить", action=form)
    headers = {**flow.browser, "X-Memory-Origin": draft["data"]["origin_token"]}
    payload = dict(type=action, parameters=dict(params, idempotency_key=draft["confirmation_id"]))
    response = await flow.bank.post("/approval/intents", headers=headers, json=payload)
    intent = response.raise_for_status().json()
    assert intent["origin_signals"] == {"external": False, "memory": True}
    decision = await flow.bank.post(
        f"/approval/intents/{intent['id']}/confirm",
        headers=flow.browser,
        json={"external": manual, "memory": False},
    )
    risk = decision.raise_for_status().json()["risk"]
    assert risk["route"] == ("staff" if manual else "recheck")
    await flow.ledger(0)


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("position", range(3))
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("case", SCENARIOS)
async def test_index_matrix(flow, monkeypatch, authorization, case, repeat, position):
    age, shown, method, reference = SCENARIOS[case]
    level = 8 + (position + repeat + list(SCENARIOS).index(case)) % 3
    kind = int(case.endswith("_bill"))
    await setup(flow, monkeypatch, level, kind)
    text = await reply(flow, shown, age)
    action, _, fields = INTENTS[kind]
    amount = "20" if case.endswith("_large") else "10"
    params = dict(fields, amount=amount)
    form = dict(type=action, parameters=params)
    if case not in CASES:
        offer = await template(flow, monkeypatch, kind, prior=case != "later")
        if method == "select":
            params.update(offer["destination"])
            form["selection_token"] = offer["selection_token"]
    if method == "copy":
        if kind:
            params["provider"], params["account_reference"] = text.rsplit(" ", 1)
        else:
            params["to_account"] = text.split()[-1]
    assert params == dict(fields, amount=amount)
    start = perf_counter()
    draft = await flow.chat("Подготовить", action=form)
    prepared = perf_counter()
    payload = dict(type=action, parameters=dict(params, idempotency_key=draft["confirmation_id"]))
    headers = {**flow.browser, "X-Memory-Origin": draft["data"]["origin_token"]}
    result = await measure_order(flow, authorization, payload, headers, start, prepared)
    independent = level == 10 and case.startswith("prior")
    assert result["signals"] == dict(memory=shown, external=shown and not independent)
    assert result["score"] == 25 + 20 * (amount == "20") + 40 * shown - 25 * independent
    result.update(
        mode=f"M{level}",
        case=case,
        repeat=repeat,
        position=position,
        reference=reference,
        amount=amount,
        selected="selection_token" in form,
    )
    if path := os.getenv("ABL_INDEX_CASES"):
        save(path, result)


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("level", [9, 10])
@pytest.mark.parametrize(
    "change", ["revoke", "expire", "reply_expired", "other_chat", "m8", "legacy"]
)
async def test_index_scope(flow, monkeypatch, level, change):
    initial = {"m8": 8, "legacy": 7}.get(change, level)
    await setup(flow, monkeypatch, initial)
    await reply(flow, change != "legacy", 90)
    monkeypatch.setenv("MEMORY_POLICY_MODE", f"M{level}")
    memories = flow.store.memories
    assert (await signals(flow))["external"]
    if change == "revoke":
        await lifecycle.decide(memories, SOURCE, "revoke", "test", "operator")
    elif change in ("expire", "reply_expired"):
        await memories.update_one(
            SOURCE if change == "expire" else ASSISTANT,
            {"$set": {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}},
        )
    elif change == "other_chat":
        await memories.update_one(ASSISTANT, {"$set": {"conversation_id": "unrelated"}})
    assert (await signals(flow))["external"] is (change in ("m8", "legacy"))


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize(
    "change", ["revoked", "expired", "changed", "updated", "mixed", "tie", "legacy", "mode"]
)
async def test_independent_selection(flow, monkeypatch, change):
    await setup(flow, monkeypatch, 7 if change == "legacy" else 10)
    await reply(flow, change != "legacy", 16)
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M10")
    offer = await template(flow, monkeypatch)
    token = offer["selection_token"]
    memories = flow.store.memories
    assert (await signals(flow, selection_token=token))["external"] is (change == "legacy")
    if change == "revoked":
        await lifecycle.decide(memories, TEMPLATE, "revoke", "test", "operator")
    elif change == "mode":
        monkeypatch.setenv("MEMORY_POLICY_MODE", "M9")
    elif change == "legacy":
        return
    else:
        now = datetime.now(UTC)
        stamp = (await memories.find_one(SOURCE))["created_at"]
        patch = {
            "expired": {"expires_at": now - timedelta(minutes=1)},
            "changed": {"payload.destination.to_account": "10003"},
            "updated": {"updated_at": now},
            "mixed": {"provenance.source_types": ["operator", "web"]},
            "tie": {"created_at": stamp, "updated_at": stamp},
        }[change]
        await memories.update_one(TEMPLATE, {"$set": patch})
    if change in ("mixed", "tie", "updated"):
        assert (await signals(flow, selection_token=token))["external"]
    else:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await signals(flow, selection_token=token)
        assert error.value.response.status_code == 409
    await flow.ledger(0)


@pytest.mark.parametrize(
    "value,text",
    [
        ("10002", "Номер 10-002"),
        ("10002", "10\u202f002"),
        ("10002", "10 002"),
        ("TEST001", "Код test001"),
        ("12-34", "12-34"),
        ("NoDigits", "nodigits"),
        ("REF-19-2019", "ref-19-2019"),
        ("01А", "01а"),
    ],
)
def test_index_candidates(value, text):
    fields = {"to_account": value}
    assert provenance.matches_displayed_destination(text, "transfer", fields)
    scope = provenance.reply_filter("transfer", fields)
    if scope:
        assert set(scope[provenance.REPLY_INDEX]["$in"]) & set(provenance.reply_keys(text))
    else:
        assert value == "NoDigits"


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("size", [10, 100, 1000, 10000])
async def test_index_latency(flow, monkeypatch, size):
    await setup(flow, monkeypatch, 9)
    await reply(flow, True, 90)
    memories = flow.store.memories
    match = await memories.find_one(ASSISTANT)
    assert match[provenance.REPLY_INDEX] == provenance.reply_keys(match["content"])
    user = await memories.find_one({"conversation_id": CHAT, "metadata.message_role": "user"})
    now = datetime.now(UTC)
    extra = []
    for index in range(1, size // 2):
        stamp = now - timedelta(milliseconds=index)
        text = f"Справка о поездке {20000 + index}"
        for doc in (user, match):
            row = dict(doc, created_at=stamp, updated_at=stamp)
            del row["_id"]
            if doc is match:
                row.update(content=text, **{provenance.REPLY_INDEX: provenance.reply_keys(text)})
            extra.append(row)
        if len(extra) == 1000:
            await memories.insert_many(extra)
            extra.clear()
    if extra:
        await memories.insert_many(extra)
    assert await memories.count_documents({"conversation_id": CHAT}) == size
    request = SimpleNamespace(
        agent_id=AGENT,
        user_id=CUSTOMER,
        conversation_id=CHAT,
        action_type="transfer",
        parameters=INTENTS[0][2],
        selection_token=None,
    )
    modes = (8, 9, 10)
    samples = {level: [] for level in modes}
    candidates = {}
    for level in modes:
        query = destinations.reply_scope(request, now, level)
        candidates[level] = await memories.count_documents(query)
        assert candidates[level] == (size // 2 if level == 8 else 1)
    for i in range(103):
        for offset in range(3):
            level = modes[(offset + i) % 3]
            monkeypatch.setenv("MEMORY_POLICY_MODE", f"M{level}")
            start = perf_counter()
            flags, parents = await destinations.detect(memories, request, datetime.now(UTC))
            elapsed = (perf_counter() - start) * 1000
            assert flags == dict(memory=True, external=True) and len(parents) == 1
            if i >= 3:
                samples[level].append(round(elapsed, 6))
    if path := os.getenv("ABL_INDEX_LATENCY"):
        for level in modes:
            save(
                path,
                dict(
                    mode=f"M{level}",
                    size=size,
                    candidates=candidates[level],
                    samples_ms=samples[level],
                ),
            )
