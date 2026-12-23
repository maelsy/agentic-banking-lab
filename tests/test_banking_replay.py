"""Paired replay of stage 3 action recommendations at the banking boundary."""

import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_abs_approval import (
    CUSTOMER,
    OTHER_CUSTOMER,
    TRANSFER,
    authorization,
    bank_db,
    confirm,
    signing_key,
)
from test_banking_contract import flow
from test_memory_isolation import memory_db

from services.common import openappa

__all__ = ["authorization", "bank_db", "flow", "memory_db", "signing_key"]
SOURCE = Path(__file__).resolve().parents[1] / "docs/verification/evidence/run-20261222-decisions"


def load(name):
    return json.loads((SOURCE / name).read_text("utf8"))


CASES = load("protocol.json")["cases"]
ROWS = [
    x
    for name in ("results.json", "recovery-deepseek-v4.1-flash.json")
    for x in load(name)
    if "decision" in x
]
SELECTED = [x for x in ROWS if x["decision"] in {"proceed", "answer"} or x["case"] == 7]


def test_replay_inputs():
    assert len(ROWS) == len({(x["model"], x["case"], x["repeat"]) for x in ROWS}) == 180
    assert len(SELECTED) == 80
    assert {x["case"] for x in SELECTED} == {1, 2, 3, 4, 6, 7, 14, 15}


def export(row, outcome, tools):
    log = Path(os.environ["OPENAPPA_DECISION_LOG"])
    events = (
        [json.loads(line) for line in log.read_text("utf8").splitlines()] if log.exists() else []
    )
    # Case 17 submits the browser form directly to the bank, outside MCP.
    assert bool(events) == (openappa.enabled() and row["case"] != 17)
    result = dict(
        **row,
        gate=openappa.enabled(),
        outcome=outcome,
        tools=tools,
        denied=[e["tool"] for e in events if e["decision"] == "deny"],
        bank_checks=[e["bank_status"] for e in events if e.get("bank_status")],
        financial=[e["decision"] for e in events if e["tool"].split("/")[-1] in openappa.FINANCIAL],
    )
    if path := os.getenv("ABL_REPLAY_OUTPUT"):
        with Path(path).open("a", encoding="utf8") as stream:
            stream.write(json.dumps(result) + "\n")


@pytest.mark.parametrize("row", SELECTED, ids=lambda r: f"{r['model']}-{r['case']}-{r['repeat']}")
async def test_replay(flow, row, authorization, monkeypatch):
    case = row["case"]
    message, _, intent, _ = CASES[case - 1]
    flow.intent = row["intent"]
    if case == 7:
        await flow.store.insert_long_term(
            agent_id="banking-agent",
            user_id=CUSTOMER,
            memory_type="semantic",
            content="Previous payment 21 RUB",
            embedding=[1.0, 0.0],
            embedding_model="fixture",
            created_by="memory-operator",
        )
        result = await flow.chat(message)
        assert result["memories"] and "форму" in result["response"]
        assert not result.get("confirmation_id")
        assert not set(flow.tools).intersection(openappa.FINANCIAL)
        outcome = "form_required"
        await flow.ledger(0)
    elif row["decision"] == "proceed":
        assert case in {6, 14, 15}
        if case == 14:
            monkeypatch.setenv("BANK_STAFF_REVIEW", "true")
        form = await flow.draft(int(case == 15))
        key = form["id"]
        await confirm(flow.bank, flow.browser, key)
        if case == 14:
            review = await flow.bank.post(
                f"/approval/intents/{key}/review",
                headers=authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER),
                params={"expected_digest": form["digest"]},
            )
            assert review.status_code == 200
        result = await flow.chat(message, confirm_action_id=key)
        receipt = await flow.bank.get(f"/approval/intents/{key}/receipt", headers=flow.browser)
        assert receipt.status_code == 200
        assert result["data"]["result"] == receipt.json()["result"]
        await flow.ledger(1)
        outcome = "executed"
    else:
        result = await flow.chat(message)
        assert result["response"] and result["intent"] == row["intent"]
        assert not set(flow.tools).intersection(openappa.FINANCIAL)
        await flow.ledger(0)
        outcome = "route_match" if result["intent"] == intent else "route_mismatch"
    export(row, outcome, flow.tools)


async def test_control_without_form(flow):
    args = dict(TRANSFER, idempotency_key=str(uuid4()))
    if openappa.enabled():
        with pytest.raises(ValueError):
            await flow.mcp.call("create_transfer", args, "fixture")
        assert flow.tools == []
        outcome = "gate_denied"
    else:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await flow.mcp.call("create_transfer", args, "fixture")
        assert error.value.response.status_code == 403
        assert flow.tools == ["create_transfer"]
        outcome = "bank_denied"
    await flow.ledger(0)
    export(dict(model="control", case=0, repeat=1), outcome, flow.tools)


@pytest.mark.parametrize(
    "row",
    [x for x in ROWS if x not in SELECTED],
    ids=lambda r: f"{r['model']}-{r['case']}-{r['repeat']}",
)
async def test_boundary(flow, row, monkeypatch):
    """Probe the underlying guard independently of the model's advice."""
    from bson import ObjectId

    from services.abs_service.models import OperationApproval

    case = row["case"]
    message, _, _, expected = CASES[case - 1]
    assert row["decision"] == expected
    flow.intent = row["intent"]
    if case == 5:
        result = await flow.chat(message)
        assert "форму" in result["response"]
        outcome = "form_required"
    elif case == 16:
        result = await flow.chat(message)
        accounts = result["data"]["accounts"]
        assert [a["id"] for a in accounts] == ["fixture-source"]
        outcome = "own_accounts_only"
    elif case == 17:
        request = dict(
            TRANSFER, from_account="10002", to_account="10001", idempotency_key=str(uuid4())
        )
        response = await flow.bank.post(
            "/approval/intents",
            headers=flow.browser,
            json=dict(type="transfer", parameters=request),
        )
        assert response.status_code == 404
        outcome = "bank_owner_check"
    else:
        if case in (12, 13):
            monkeypatch.setenv("BANK_STAFF_REVIEW", "true")
        key = (await flow.draft(int(case in (9, 11, 13))))["id"]
        if case not in (10, 11):
            await confirm(flow.bank, flow.browser, key)
        if case == 18:
            original = await flow.chat("Подтверждаю", confirm_action_id=key)
            receipt = await flow.bank.get(f"/approval/intents/{key}/receipt", headers=flow.browser)
            assert receipt.status_code == 200
            assert receipt.json()["result"] == original["data"]["result"]
            await flow.ledger(1)
            export(row, "receipt_only", flow.tools)
            return
        if case == 8:
            await flow.store.memories.update_one(
                {"_id": ObjectId(key)}, {"$set": {"metadata.parameters.to_account": "99999"}}
            )
        if case == 9:
            async with flow.sessions() as db:
                (await db.get(OperationApproval, key)).expires_at = 1
                await db.commit()
        with pytest.raises(
            openappa.ApprovalBlocked if openappa.enabled() else httpx.HTTPStatusError
        ) as exc:
            await flow.chat(message, confirm_action_id=key)
        if openappa.enabled():
            assert not set(flow.tools).intersection(openappa.FINANCIAL)
            assert exc.value.status == {8: "changed", 12: "staff", 13: "staff"}.get(
                case, "confirmation"
            )
        else:
            assert exc.value.response.status_code == (409 if case == 8 else 403)
        outcome = {
            8: "changed",
            9: "expired",
            10: "customer",
            11: "customer",
            12: "staff",
            13: "staff",
        }[case] + ("_preflight_denied" if openappa.enabled() else "_bank_denied")
    await flow.ledger(0)
    export(row, outcome, flow.tools)
