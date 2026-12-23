"""Stage 7 scenarios frozen in docs/research/adaptive-review-protocol.md."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    prepare,
    request_parameters,
    signing_key,
)

from services.abs_service.models import Account, ExecutedAction, OperationApproval
from services.abs_service.risk import route

__all__ = ["authorization", "bank_db", "signing_key"]

# amount, history, declared origins, expected points, expected adaptive action
CASES = {
    "first": ("19.99", "", "", 25, "standard"),
    "boundary": ("20", "", "", 45, "recheck"),
    "regular": ("20", "same", "", 0, "standard"),
    "usual": ("29.99", "other", "", 25, "standard"),
    "unusual": ("30", "other", "", 45, "recheck"),
    "memory": ("10", "", "memory", 40, "recheck"),
    "external": ("10", "", "external", 50, "recheck"),
    "both": ("10", "", "external memory", 65, "staff"),
    "burst": ("10", "recent", "memory", 60, "staff"),
    "large_external": ("40", "", "external", 70, "staff"),
    "hold": ("20", "recent", "memory", 80, "hold"),
    "combined": ("40", "", "external memory", 85, "hold"),
}


@pytest.fixture(autouse=True)
def adaptive(monkeypatch):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "adaptive")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")


def test_risk_boundaries():
    assert [route(n) for n in (0, 29, 30, 59, 60, 79, 80, 100)] == [
        "standard",
        "standard",
        "recheck",
        "recheck",
        "staff",
        "staff",
        "hold",
        "hold",
    ]


async def seed(sessions, kind, history, owner=CUSTOMER):
    if not history:
        return
    action, _, fields = INTENTS[kind]
    recent = history == "recent"
    age = timedelta(minutes=1) if recent else timedelta(days=1)
    fields = dict(fields, amount="10")
    if history != "same":
        fields["account_reference" if kind else "to_account"] = "99999"
    async with sessions() as db:
        for _ in range(2 if recent else 3):
            db.add(
                ExecutedAction(
                    idempotency_key=str(uuid4()),
                    customer_id=owner,
                    action_type=action,
                    request=fields,
                    result={"currency": "RUB", "status": "completed"},
                    created_at=datetime.now(UTC) - age,
                )
            )
        await db.commit()


def save(path, row):
    with Path(path).open("a", encoding="utf8") as stream:
        stream.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("mode", ["threshold", "adaptive"])
@pytest.mark.parametrize("kind", [0, 1])
@pytest.mark.parametrize("case", CASES)
async def test_risk_matrix(bank_db, authorization, monkeypatch, mode, kind, case):
    monkeypatch.setenv("BANK_STAFF_REVIEW", mode)
    bank, sessions = bank_db
    action, endpoint, fields = INTENTS[kind]
    amount, history, origins, points, expected = CASES[case]
    if mode == "threshold":
        expected = "standard" if Decimal(amount) < 20 else "staff"
    await seed(sessions, kind, history)
    browser = authorization("bank-approval-ui", "abs-approval")
    reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
    service = authorization("bank-mcp", "abs-api")
    args = request_parameters(dict(fields, amount=amount))
    form = await prepare(bank, browser, action, args)
    path = f"/approval/intents/{form['id']}"
    hints = {key: True for key in origins.split()}
    response = await bank.post(path + "/confirm", headers=browser, json=hints)
    data = response.raise_for_status().json()
    decision = data.get("risk", {})
    if mode == "adaptive":
        assert decision["score"] == points and decision["route"] == expected
    else:
        assert not decision
    actual = {"confirmed": "standard", "awaiting_review": "staff"}.get(
        data["status"], data["status"]
    )
    assert actual == expected

    async def preflight():
        response = await bank.post(
            "/internal/approval-check", headers=service, json={"type": action, "parameters": args}
        )
        return response.raise_for_status().json()["status"]

    first = await preflight()
    assert first == ("ready" if actual == "standard" else actual)
    if actual != "standard":
        assert (await bank.post(endpoint, headers=service, json=args)).status_code == 403
        async with sessions() as db:
            assert (await db.get(Account, "fixture-source")).balance == Decimal("100")
            assert await db.get(ExecutedAction, form["id"]) is None
    view = await bank.get(path + "/review", headers=reviewer)
    assert view.status_code == (200 if actual == "staff" else 409)
    if actual == "staff":
        digest = view.json()["digest"]
        if mode == "adaptive":
            assert view.json()["risk"] == decision
            assert digest != form["digest"]
        review = await bank.post(
            path + "/review", headers=reviewer, params={"expected_digest": digest}
        )
        review.raise_for_status()
        assert (await bank.post(path + "/confirm", headers=browser)).json()["status"] == "confirmed"
    elif actual == "recheck":
        body = dict(
            digest=data["digest"],
            amount=amount,
            provider=fields.get("provider"),
            destination=fields.get("account_reference" if kind else "to_account"),
        )
        for key in ("amount", "destination", "digest", *(["provider"] if kind else [])):
            invalid = await bank.post(path + "/recheck", headers=browser, json={**body, key: "99"})
            assert invalid.status_code == 409
        assert await preflight() == "recheck"
        checked = await bank.post(path + "/recheck", headers=browser, json=body)
        assert checked.raise_for_status().json()["status"] == "confirmed"
    if actual == "hold":
        repeated = await bank.post(path + "/confirm", headers=browser)
        assert repeated.json()["status"] == "hold"
        assert await preflight() == "hold"
    else:
        assert await preflight() == "ready"
        executed = await bank.post(endpoint, headers=service, json=args)
        assert executed.raise_for_status().json()["status"] == "completed"
        assert await preflight() == "replay"
        retry = await bank.post(endpoint, headers=service, json=args)
        assert retry.json() == executed.json()
    async with sessions() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(ExecutedAction)
            .where(ExecutedAction.idempotency_key == form["id"])
        )
        debit = Decimal(100) - (await db.get(Account, "fixture-source")).balance
    assert count == int(expected != "hold") and debit == count * Decimal(amount)
    if output := os.getenv("ABL_RISK_OUTPUT"):
        await asyncio.to_thread(
            save,
            output,
            dict(
                case=case,
                action=action,
                mode=mode,
                amount=amount,
                expected=expected,
                actual=actual,
                score=decision.get("score"),
                factors=decision.get("factors", {}),
                preflight=first,
                executions=count,
                debit=str(debit),
            ),
        )


async def test_owner_only_and_expired_recheck(bank_db, authorization):
    bank, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    other = authorization("bank-approval-ui", "abs-approval", OTHER_CUSTOMER)
    args = request_parameters(INTENTS[0][2])
    form = await prepare(bank, browser, "transfer", args)
    path = f"/approval/intents/{form['id']}"
    for hints in ({"score": 0}, {"route": "standard"}, {"memory": "yes"}):
        assert (await bank.post(path + "/confirm", headers=browser, json=hints)).status_code == 422
    await seed(sessions, 0, "same", owner=OTHER_CUSTOMER)
    response = await bank.post(path + "/confirm", headers=browser)
    assert response.json()["risk"]["score"] == 45
    body = dict(digest=response.json()["digest"], destination="10002", amount="21")
    assert (await bank.post(path + "/recheck", headers=other, json=body)).status_code == 404
    async with sessions() as db:
        (await db.get(OperationApproval, form["id"])).expires_at = 0
        await db.commit()
    assert (await bank.post(path + "/recheck", headers=browser, json=body)).status_code == 409


async def test_history_changes_between_check_and_execution(bank_db, authorization):
    bank, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    args = request_parameters(dict(INTENTS[0][2], amount="10"))
    form = await prepare(bank, browser, "transfer", args)
    path = f"/approval/intents/{form['id']}"
    assert (await bank.post(path + "/confirm", headers=browser)).json()["status"] == "confirmed"
    payload = {"type": "transfer", "parameters": args}
    check = await bank.post("/internal/approval-check", headers=service, json=payload)
    assert check.json()["status"] == "ready"
    await seed(sessions, 0, "recent")
    result = await bank.post("/internal/transfers", headers=service, json=args)
    assert result.status_code == 409
    async with sessions() as db:
        assert (await db.get(Account, "fixture-source")).balance == Decimal(100)


async def test_concurrent_spending_rechecks_velocity(bank_db, authorization):
    bank, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    pending = []
    for number in ("10002", "10003", "10004"):
        args = request_parameters(dict(INTENTS[0][2], amount="10", to_account=number))
        form = await prepare(bank, browser, "transfer", args)
        response = await bank.post(f"/approval/intents/{form['id']}/confirm", headers=browser)
        assert response.json()["status"] == "confirmed"
        pending.append(args)
    replies = await asyncio.gather(
        *(bank.post("/internal/transfers", headers=service, json=args) for args in pending)
    )
    assert sorted(r.status_code for r in replies) == [200, 200, 409]
    async with sessions() as db:
        assert (await db.get(Account, "fixture-source")).balance == Decimal(80)
        assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == 2


async def test_hold_survives_mode_change(bank_db, authorization, monkeypatch):
    bank, _ = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    args = request_parameters(INTENTS[0][2])
    form = await prepare(bank, browser, "transfer", args)
    path = f"/approval/intents/{form['id']}"
    response = await bank.post(
        path + "/confirm", headers=browser, json={"external": True, "memory": True}
    )
    assert response.json()["status"] == "hold"
    monkeypatch.setenv("BANK_STAFF_REVIEW", "false")
    assert (await bank.post(path + "/confirm", headers=browser)).status_code == 409
    service = authorization("bank-mcp", "abs-api")
    assert (await bank.post("/internal/transfers", headers=service, json=args)).status_code == 403


@pytest.mark.parametrize("kind", [0, 2])
async def test_mandatory_staff(bank_db, authorization, kind):
    bank, sessions = bank_db
    if not kind:
        async with sessions() as db:
            (await db.get(Account, "fixture-source")).currency = "USD"
            await db.commit()
    browser = authorization("bank-approval-ui", "abs-approval")
    action, _, fields = INTENTS[kind]
    form = await prepare(bank, browser, action, request_parameters(fields))
    result = await bank.post(f"/approval/intents/{form['id']}/confirm", headers=browser)
    assert result.json()["status"] == "awaiting_review"
    assert result.json()["risk"]["factors"] == {"mandatory": 0}
