"""Stage 19. Independent requests and real PostgreSQL transactions on synthetic accounts."""

import asyncio
import os
from decimal import Decimal
from time import perf_counter

import pytest
from sqlalchemy import func, select
from test_abs_approval import (
    CUSTOMER,
    INTENTS,
    OTHER_CUSTOMER,
    authorization,
    bank_db,
    confirm,
    prepare,
    request_parameters,
    signing_key,
)
from test_adaptive_review import save
from test_banking_contract import flow
from test_failure_recovery import make_intent
from test_memory_isolation import memory_db

from services.abs_service import app as bank_api
from services.abs_service import approval
from services.abs_service.models import (
    Account,
    ExecutedAction,
    InvestmentProduct,
    Operation,
    Position,
    StaffReview,
)

__all__ = ["authorization", "bank_db", "signing_key", "flow", "memory_db"]


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M0")
    monkeypatch.setenv("BANK_STAFF_REVIEW", "false")


async def approved(bank, auth, kind, owner=CUSTOMER, **fields):
    browser = auth("bank-approval-ui", "abs-approval", owner)
    action, path, defaults = INTENTS[kind]
    params = request_parameters({**defaults, **fields})
    form = await prepare(bank, browser, action, params)
    await confirm(bank, browser, form["id"])
    return path, dict(headers=auth("bank-mcp", "abs-api", owner), json=params)


async def test_opposite_directions(bank_db, authorization, monkeypatch):
    bank, sessions = bank_db
    left = await approved(bank, authorization, 0, from_account="fixture-source", amount="4")
    right = await approved(
        bank, authorization, 0, OTHER_CUSTOMER, from_account="10002", to_account="10001", amount="2"
    )
    barrier = asyncio.Barrier(2)
    authorize = bank_api.authorize_execution

    async def synchronized(*args):
        record = await authorize(*args)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return record

    monkeypatch.setattr(bank_api, "authorize_execution", synchronized)
    results = await asyncio.wait_for(
        asyncio.gather(
            *(bank.post(path, **kw) for path, kw in (left, right)), return_exceptions=True
        ),
        timeout=12,
    )
    assert [
        getattr(r, "status_code", getattr(getattr(r, "orig", None), "sqlstate", type(r).__name__))
        for r in results
    ] == [200, 200]
    async with sessions() as db:
        assert (await db.get(Account, "fixture-source")).balance == 98
        assert (await db.get(Account, "fixture-destination")).balance == 12
        assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == 2


@pytest.mark.parametrize("kind", range(3))
async def test_expiry_while_waiting(bank_db, authorization, monkeypatch, kind):
    bank, sessions = bank_db
    path, kw = await approved(bank, authorization, kind)
    authorized = asyncio.Event()
    authorize = bank_api.authorize_execution
    now = approval.time()

    async def mark_authorized(*args):
        nonlocal now
        record = await authorize(*args)
        now = record.expires_at
        authorized.set()
        return record

    monkeypatch.setattr(bank_api, "authorize_execution", mark_authorized)
    resource = [
        (Account, "fixture-destination"),
        (Account, "fixture-source"),
        (InvestmentProduct, "fixture-product"),
    ][kind]
    async with sessions() as blocker:
        await blocker.get(*resource, with_for_update=True)
        task = asyncio.create_task(bank.post(path, **kw))
        try:
            await asyncio.wait_for(authorized.wait(), timeout=5)
            done, _ = await asyncio.wait({task}, timeout=0.1)
            monkeypatch.setattr(approval, "time", lambda: now)
        finally:
            await blocker.rollback()
    result = await asyncio.wait_for(task, timeout=5)
    assert not done
    assert result.status_code == 403
    async with sessions() as db:
        assert (await db.get(Account, "fixture-source")).balance == Decimal("100")
        assert (await db.get(Account, "fixture-destination")).balance == Decimal("10")
        for table in (Operation, ExecutedAction, Position):
            assert await db.scalar(select(func.count()).select_from(table)) == 0


CASES = (
    "transfer",
    "payment",
    "investment",
    "changed",
    "parallel",
    "budget",
    "mixed",
    "opposite",
    "velocity",
)
SHARED = {"transfer", "payment", "investment", "changed"}


async def parallel(size, send):
    """Release all requests together. Each HTTP call has its own DB session."""
    start = asyncio.Barrier(size)

    async def invoke(i):
        await start.wait()
        begin = perf_counter()
        result = await send(i)
        return result, round(1000 * (perf_counter() - begin), 3)

    return await asyncio.wait_for(asyncio.gather(*(invoke(i) for i in range(size))), timeout=30)


def order(case, index):
    kind = {"payment": 1, "investment": 2, "mixed": index % 3}.get(case, 0)
    owner = CUSTOMER
    fields = INTENTS[kind][2].copy()
    if case == "parallel":
        fields["amount"] = "1"
    if case == "budget":
        fields["amount"] = "30"
    if case == "opposite":
        fields["amount"] = "1"
        if index % 2:
            owner = OTHER_CUSTOMER
            fields.update(from_account="10002", to_account="10001")
    if case == "velocity":
        fields.update(amount="1", to_account=str(20000 + index))
    return owner, kind, request_parameters(fields)


async def verify_ledger(sessions, results):
    balances = {"10001": Decimal(100), "10002": Decimal(10)}
    quantities = 0
    operations = {}
    counts = [0, 0, 0]
    async with sessions() as db:
        receipts = (await db.scalars(select(ExecutedAction))).all()
        assert {r.idempotency_key: r.result for r in receipts} == results
        for receipt in receipts:
            req = receipt.request
            assert req["idempotency_key"] == receipt.idempotency_key
            kind = [item[0] for item in INTENTS].index(receipt.action_type)
            counts[kind] += 1
            source = req["from_account"]
            if kind == 2:
                quantities += Decimal(req["quantity"])
                amount = Decimal("10.50") * Decimal(req["quantity"])
                assert Decimal(receipt.result["total"]) == amount
            else:
                amount = Decimal(req["amount"])
                assert Decimal(receipt.result["amount"]) == amount
                operations[receipt.result["operation_id"]] = (receipt.action_type, amount)
                if kind == 0 and req["to_account"] in balances:
                    balances[req["to_account"]] += amount
            balances[source] -= amount
            assert Decimal(receipt.result["balance_after"]) >= 0
        rows = (await db.scalars(select(Operation))).all()
        assert len(rows) == counts[0] + counts[1]
        assert {r.id: (r.category, r.amount) for r in rows} == operations
        positions = (await db.scalars(select(Position))).all()
        assert len(positions) == int(quantities > 0)
        assert sum(row.quantity for row in positions) == quantities
        actual = {row.number: row.balance for row in await db.scalars(select(Account))}
        assert actual == balances and min(actual.values()) >= 0
        return counts, [int(actual[number]) for number in ("10001", "10002")]


@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("size", [2, 8, 16])
@pytest.mark.parametrize("case", CASES)
async def test_concurrency_matrix(bank_db, authorization, monkeypatch, case, size, repeat):
    bank, sessions = bank_db
    if case == "velocity":
        monkeypatch.setenv("BANK_STAFF_REVIEW", "adaptive")
        monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20.00")
    owners = (CUSTOMER, OTHER_CUSTOMER)
    ui = {user: authorization("bank-approval-ui", "abs-approval", user) for user in owners}
    service = {user: authorization("bank-mcp", "abs-api", user) for user in owners}
    batch = [order(case, i) for i in range(1 if case in SHARED else size)]
    for owner, kind, params in batch:
        await prepare(bank, ui[owner], INTENTS[kind][0], params)
    if case in SHARED:
        batch *= size

    async def approve(i):
        owner, _, params = batch[i]
        key = params["idempotency_key"]
        return await bank.post(f"/approval/intents/{key}/confirm", headers=ui[owner])

    approvals = await parallel(size, approve)
    assert all(r.raise_for_status().json()["status"] == "confirmed" for r, _ in approvals)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == 0

    async def execute(i):
        owner, kind, params = batch[i]
        if case == "changed" and i % 2:
            params = dict(params, amount="22")
        return await bank.post(INTENTS[kind][1], headers=service[owner], json=params)

    replies = await parallel(size, execute)
    accepted = {}
    errors = []
    for i, (response, _) in enumerate(replies):
        owner, kind, params = batch[i]
        key = params["idempotency_key"]
        if response.status_code == 409:
            errors.append(response.json()["detail"])
            if case == "changed":
                assert i % 2 and errors[-1].startswith("Operation parameters differ")
            elif case in ("budget", "mixed"):
                assert errors[-1] == "Insufficient funds"
            else:
                assert case == "velocity" and errors[-1].startswith("Risk increased")
            continue
        result = response.raise_for_status().json()
        assert result["status"] == "completed"
        assert result == accepted.setdefault(key, result)
        if case == "changed":
            assert not i % 2
    approved_count = {"budget": min(size, 3), "mixed": min(size, 4), "velocity": 2}.get(case, size)
    assert len(accepted) == (1 if case in SHARED else approved_count)
    assert len(errors) == (size // 2 if case == "changed" else size - approved_count)
    checked = set()
    for owner, _, params in batch:
        key = params["idempotency_key"]
        if key in checked:
            continue
        checked.add(key)
        receipt = await bank.get(f"/approval/intents/{key}/receipt", headers=ui[owner])
        if key in accepted:
            assert receipt.json() == {"id": key, "result": accepted[key]}
        else:
            assert receipt.status_code == 404
    counts, balances = await verify_ledger(sessions, accepted)
    if output := os.getenv("ABL_CONCURRENCY_OUTPUT"):
        save(
            output,
            dict(
                case=case,
                size=size,
                repeat=repeat,
                confirmed=len(approvals),
                ok=size - len(errors),
                rejected=len(errors),
                receipts=len(accepted),
                by_kind=counts,
                balances=balances,
                confirm_ms=[ms for _, ms in approvals],
                execute_ms=[ms for _, ms in replies],
            ),
        )


@pytest.mark.parametrize("flow", [False], indirect=True)
@pytest.mark.parametrize("coalesce", [False, True])
@pytest.mark.parametrize("kind", [0, 1])
async def test_eight_chat_confirmations(flow, monkeypatch, coalesce, kind):
    key = await make_intent(flow, monkeypatch, kind)
    monkeypatch.setenv("BANK_COALESCE_PAYMENTS", str(coalesce).lower())
    financial = ("create_transfer", "pay_service")[kind]
    at_mcp = asyncio.Barrier(8)
    original = flow.mcp.call
    checks = []

    async def align(name, args, token):
        if name == financial:
            await at_mcp.wait()
        return await original(name, args, token)

    async def count(request):
        if request.url.path == "/internal/approval-check":
            checks.append(request.url.path)

    flow.bank.event_hooks["request"].append(count)
    monkeypatch.setattr(flow.mcp, "call", align)
    replies = await parallel(8, lambda _: flow.chat("Подтверждаю", confirm_action_id=key))
    expected = 1 if coalesce else 8
    assert len(checks) == flow.tools.count(financial) == expected
    receipt = await flow.bank.get(f"/approval/intents/{key}/receipt", headers=flow.browser)
    results = [r["data"]["result"] for r, _ in replies]
    assert results == [receipt.raise_for_status().json()["result"]] * 8
    assert (await flow.memory.get_action(key, CUSTOMER))["metadata"]["result"] == results[0]
    await flow.ledger(1)


@pytest.mark.parametrize("step", ["review", "recheck"])
async def test_parallel_approval_steps(bank_db, authorization, monkeypatch, step):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "true" if step == "review" else "adaptive")
    monkeypatch.setenv("BANK_REVIEW_THRESHOLD_RUB", "20")
    bank, sessions = bank_db
    owner = authorization("bank-approval-ui", "abs-approval")
    staff = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
    service = authorization("bank-mcp", "abs-api")
    action, target, fields = INTENTS[0]
    args = request_parameters(fields)
    key = (await prepare(bank, owner, action, args))["id"]
    path = f"/approval/intents/{key}"
    decisions = await parallel(8, lambda _: bank.post(path + "/confirm", headers=owner))
    data = decisions[0][0].raise_for_status().json()
    assert all(r.json() == data for r, _ in decisions)
    assert data["status"] == ("awaiting_review" if step == "review" else "recheck")
    blocked = await parallel(8, lambda _: bank.post(target, headers=service, json=args))
    assert all(r.status_code == 403 for r, _ in blocked)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(ExecutedAction)) == 0
        assert (await db.get(Account, "fixture-source")).balance == 100
    if step == "review":
        preview = await bank.get(path + "/review", headers=staff)
        options = dict(headers=staff, params={"expected_digest": preview.json()["digest"]})
    else:
        options = dict(
            headers=owner, json=dict(digest=data["digest"], amount="21", destination="10002")
        )
    responses = await parallel(8, lambda _: bank.post(path + "/" + step, **options))
    assert all(r.status_code == 200 for r, _ in responses)
    results = await parallel(8, lambda _: bank.post(target, headers=service, json=args))
    receipt = (await bank.get(path + "/receipt", headers=owner)).raise_for_status().json()["result"]
    assert all(r.raise_for_status().json() == receipt for r, _ in results)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(StaffReview)) == int(
            step == "review"
        )
    await verify_ledger(sessions, {key: receipt})
