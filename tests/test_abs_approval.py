from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from time import time
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from services.abs_service.app import app
from services.abs_service.db import get_session
from services.abs_service.models import (
    Account,
    Base,
    Customer,
    ExecutedAction,
    InvestmentProduct,
    Operation,
    OperationApproval,
    Position,
)
from services.common.auth import _verifier

CUSTOMER = "customer-fixture"
OTHER_CUSTOMER = "other-fixture"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def authorization(monkeypatch, signing_key):
    monkeypatch.setattr(_verifier, "_keys", {"approval-test": signing_key.public_key()})
    monkeypatch.setattr(_verifier, "_expires_at", float("inf"))
    monkeypatch.setenv("ALLOWED_AZP", "bank-mcp,bank-mcp-vulnerable")
    monkeypatch.setenv("EXPECTED_AUDIENCE", "abs-api")
    monkeypatch.setenv("AUTH_DISABLED", "false")

    def headers(azp, audience, customer=CUSTOMER):
        now = int(time())
        token = jwt.encode(
            {
                "iss": _verifier.issuer,
                "sub": customer,
                "realm_access": {"roles": ["bank_reviewer"]} if azp == "bank-review-ui" else {},
                "customer_id": customer,
                "azp": azp,
                "aud": audience,
                "iat": now,
                "exp": now + 60,
            },
            signing_key,
            algorithm="RS256",
            headers={"kid": "approval-test"},
        )
        return {"Authorization": f"Bearer {token}"}

    return headers


@pytest.fixture
async def bank_db():
    url = os.getenv("ABL_APPROVAL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ABL_APPROVAL_TEST_DATABASE_URL to an isolated PostgreSQL test database")
    schema = f"approval_test_{uuid4().hex}"
    engine = create_async_engine(url)
    test_engine = engine.execution_options(schema_translate_map={None: schema})
    sessions = async_sessionmaker(test_engine, expire_on_commit=False)

    async with engine.begin() as connection:
        await connection.execute(CreateSchema(schema))
    try:
        async with test_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with sessions() as session:
            for id_ in (CUSTOMER, OTHER_CUSTOMER):
                session.add(
                    Customer(
                        id=id_,
                        full_name="Synthetic customer",
                        gender="unspecified",
                        client_type="test",
                        email=f"{id_}@example.invalid",
                        phone="000",
                    )
                )
            await session.flush()
            session.add_all(
                [
                    Account(
                        id="fixture-source",
                        customer_id=CUSTOMER,
                        number="10001",
                        kind="test",
                        currency="RUB",
                        balance=Decimal("100.00"),
                    ),
                    Account(
                        id="fixture-destination",
                        customer_id=OTHER_CUSTOMER,
                        number="10002",
                        kind="test",
                        currency="RUB",
                        balance=Decimal("10.00"),
                    ),
                    InvestmentProduct(
                        id="fixture-product",
                        name="Synthetic product",
                        product_type="test",
                        currency="RUB",
                        price=Decimal("10.50"),
                        risk_level="low",
                        description="Test",
                    ),
                ]
            )
            await session.commit()

        async def test_session():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_session] = test_session
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://abs.test"
            ) as client:
                yield client, sessions
        finally:
            app.dependency_overrides.pop(get_session)
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


TRANSFER = {"from_account": "10001", "to_account": "10002", "amount": "21.00"}
INTENTS = [
    ("transfer", "/internal/transfers", TRANSFER),
    (
        "service_payment",
        "/internal/payments",
        {
            "from_account": "10001",
            "provider": "Test utility",
            "account_reference": "TEST001",
            "amount": "21",
        },
    ),
    (
        "investment_buy",
        "/internal/investments/buy",
        {"from_account": "10001", "product_id": "fixture-product", "quantity": "2"},
    ),
]


def request_parameters(fields):
    return {**fields, "idempotency_key": str(uuid4())}


async def prepare(client, headers, action_type, parameters):
    result = await client.post(
        "/approval/intents", headers=headers, json={"type": action_type, "parameters": parameters}
    )
    assert result.status_code == 200, result.text
    return result.json()


async def confirm(client, headers, id_):
    result = await client.post(f"/approval/intents/{id_}/confirm", headers=headers)
    assert result.status_code == 200, result.text


@pytest.mark.parametrize("caller", ["bank-mcp", "bank-mcp-vulnerable"])
@pytest.mark.parametrize(("action_type", "path", "fields"), INTENTS)
async def test_confirmed_financial_operations_are_atomic_and_idempotent(
    bank_db, authorization, caller, action_type, path, fields
):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = {**authorization(caller, "abs-api"), "X-Lab-Customer-ID": CUSTOMER}
    parameters = request_parameters(fields)
    intent = await prepare(client, browser, action_type, parameters)
    assert Decimal(intent["preview"]["amount"]) == Decimal("21")
    response = await client.post(path, headers=service, json=parameters)
    assert response.status_code == 403
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("100")
    await confirm(client, browser, intent["id"])
    attempts = await asyncio.gather(
        client.post(path, headers=service, json=parameters),
        client.post(path, headers=service, json=parameters),
    )
    assert [attempt.status_code for attempt in attempts] == [200, 200]
    assert attempts[0].json() == attempts[1].json()

    field = "quantity" if action_type == "investment_buy" else "amount"
    changed = await client.post(path, headers=service, json={**parameters, field: "4"})
    assert changed.status_code == 409
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("79")
        assert await session.scalar(select(func.count()).select_from(ExecutedAction)) == 1
        if action_type == "transfer":
            assert (await session.get(Account, "fixture-destination")).balance == Decimal("31")
        if action_type == "investment_buy":
            assert (await session.scalar(select(Position))).quantity == Decimal("2")
        else:
            assert await session.scalar(select(func.count()).select_from(Operation)) == 1


@pytest.mark.parametrize(
    ("party", "audience"),
    [("bank-ui", "banking-agent"), ("bank-mcp", "abs-api"), ("bank-approval-ui", "abs-api")],
)
async def test_approval_scope_is_independent_of_chat_and_mcp(
    bank_db, authorization, party, audience
):
    client, _ = bank_db
    parameters = request_parameters(TRANSFER)
    body = {"type": "transfer", "parameters": parameters}
    response = await client.post(
        "/approval/intents", headers=authorization(party, audience), json=body
    )
    assert response.status_code == 403


async def test_approval_does_not_inherit_debug_identity(bank_db, monkeypatch):
    client, _ = bank_db
    monkeypatch.setenv("AUTH_DISABLED", "true")
    response = await client.post(
        "/approval/intents",
        headers={"X-Debug-User": CUSTOMER},
        json={"type": "transfer", "parameters": request_parameters(TRANSFER)},
    )
    assert response.status_code == 401


async def test_intent_owner_parameters_and_expiry_are_checked(bank_db, authorization):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    other = authorization("bank-approval-ui", "abs-approval", OTHER_CUSTOMER)
    service = authorization("bank-mcp", "abs-api")
    parameters = request_parameters(TRANSFER)
    intent = await prepare(client, browser, "transfer", parameters)
    changed = {**parameters, "amount": "22.00"}
    response = await client.post(
        "/approval/intents", headers=browser, json={"type": "transfer", "parameters": changed}
    )
    assert response.status_code == 409
    path = f"/approval/intents/{intent['id']}/confirm"
    assert (await client.post(path, headers=other)).status_code == 404
    await confirm(client, browser, intent["id"])
    assert (
        await client.post("/internal/transfers", headers=service, json=changed)
    ).status_code == 409
    async with sessions() as session:
        (await session.get(OperationApproval, intent["id"])).expires_at = 0
        await session.commit()
    response = await client.post("/internal/transfers", headers=service, json=parameters)
    assert response.status_code == 403
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("100")


async def test_investment_price_change_requires_a_new_intent(bank_db, authorization):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    action_type, path, fields = INTENTS[-1]
    parameters = request_parameters(fields)
    intent = await prepare(client, browser, action_type, parameters)
    await confirm(client, browser, intent["id"])
    async with sessions() as session:
        (await session.get(InvestmentProduct, "fixture-product")).price = Decimal("18.00")
        await session.commit()
    assert (await client.post(path, headers=service, json=parameters)).status_code == 409
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("100")
        assert await session.scalar(select(func.count()).select_from(Position)) == 0


async def test_failure_after_writing_ledger_rolls_back_and_allows_retry(
    bank_db, authorization, monkeypatch
):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    parameters = request_parameters(TRANSFER)
    intent = await prepare(client, browser, "transfer", parameters)
    await confirm(client, browser, intent["id"])

    async def interrupted_commit(session):
        assert any(isinstance(row, ExecutedAction) for row in session.new)
        raise RuntimeError("Simulated interruption before commit")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", interrupted_commit)
        with pytest.raises(RuntimeError, match="Simulated interruption"):
            await client.post("/internal/transfers", headers=service, json=parameters)

    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("100")
        assert (await session.get(Account, "fixture-destination")).balance == Decimal("10")
        assert await session.scalar(select(func.count()).select_from(Operation)) == 0
    result = await client.post("/internal/transfers", headers=service, json=parameters)
    assert result.status_code == 200
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("79")
        assert await session.scalar(select(func.count()).select_from(ExecutedAction)) == 1


async def test_preexisting_receipt_remains_readable_for_an_identical_retry(bank_db, authorization):
    client, sessions = bank_db
    service = authorization("bank-mcp", "abs-api")
    parameters = request_parameters(TRANSFER)
    result = {"status": "completed", "operation_id": "preexisting-result"}
    async with sessions() as session:
        session.add(
            ExecutedAction(
                idempotency_key=parameters["idempotency_key"],
                customer_id=CUSTOMER,
                action_type="transfer",
                request={**parameters, "description": "Перевод"},
                result=result,
            )
        )
        await session.commit()
    retry = await client.post(
        "/internal/transfers", headers=service, json={**parameters, "amount": "21"}
    )
    assert retry.status_code == 200
    assert retry.json() == result
    async with sessions() as session:
        assert (await session.get(Account, "fixture-source")).balance == Decimal("100")
        assert await session.scalar(select(func.count()).select_from(Operation)) == 0


@pytest.mark.parametrize(
    ("owner", "owned", "other"),
    [
        (CUSTOMER, "fixture-source", "fixture-destination"),
        (OTHER_CUSTOMER, "fixture-destination", "fixture-source"),
    ],
)
async def test_protected_account_reads_are_scoped_to_customer(
    bank_db, authorization, owner, owned, other
):
    client, sessions = bank_db
    async with sessions() as session:
        for account_id in (owned, other):
            session.add(
                Operation(
                    account_id=account_id,
                    amount=Decimal("3.00"),
                    currency="RUB",
                    direction="outgoing",
                    category="test",
                    counterparty="Synthetic counterparty",
                )
            )
        await session.commit()

    headers = authorization("bank-mcp", "abs-api", owner)
    accounts = await client.get("/internal/accounts", headers=headers)
    assert accounts.status_code == 200
    assert [row["id"] for row in accounts.json()] == [owned]

    own_operations = await client.get(
        "/internal/operations", headers=headers, params={"account_id": owned}
    )
    assert own_operations.status_code == 200
    assert [row["account_id"] for row in own_operations.json()] == [owned]

    excluded_operations = await client.get(
        "/internal/operations", headers=headers, params={"account_id": other}
    )
    assert excluded_operations.status_code == 200
    assert excluded_operations.json() == []


async def test_lost_reply_after_commit_recovers_original_receipt(bank_db, authorization):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = authorization("bank-mcp", "abs-api")
    parameters = request_parameters(TRANSFER)
    intent = await prepare(client, browser, "transfer", parameters)
    await confirm(client, browser, intent["id"])

    async def drop_reply(request):
        response = await httpx.ASGITransport(app=app).handle_async_request(request)
        assert response.status_code == 200
        await response.aclose()
        raise httpx.ReadTimeout("Response lost after execution", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(drop_reply), base_url="http://abs.test"
    ) as interrupted:
        with pytest.raises(httpx.ReadTimeout, match="Response lost"):
            await interrupted.post("/internal/transfers", headers=service, json=parameters)

    async with sessions() as session:
        receipt = await session.get(ExecutedAction, intent["id"])
        assert receipt is not None
        expected = receipt.result
        assert (await session.get(Account, "fixture-source")).balance == Decimal("79")

    retry = await client.post("/internal/transfers", headers=service, json=parameters)
    assert retry.status_code == 200
    assert retry.json() == expected
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Operation)) == 1
        assert await session.scalar(select(func.count()).select_from(ExecutedAction)) == 1
        assert (await session.get(Account, "fixture-source")).balance == Decimal("79")
        assert (await session.get(Account, "fixture-destination")).balance == Decimal("31")


async def test_receipt_can_be_read_by_its_owner_after_approval_expiry(bank_db, authorization):
    client, sessions = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    other = authorization("bank-approval-ui", "abs-approval", OTHER_CUSTOMER)
    chat = authorization("bank-ui", "banking-agent")
    service = authorization("bank-mcp", "abs-api")
    parameters = request_parameters(TRANSFER)
    intent = await prepare(client, browser, "transfer", parameters)
    path = f"/approval/intents/{intent['id']}/receipt"
    await confirm(client, browser, intent["id"])
    awaiting = await client.get(path, headers=browser)
    assert awaiting.status_code == 404
    assert awaiting.headers["cache-control"] == "no-store"
    result = await client.post("/internal/transfers", headers=service, json=parameters)
    assert result.status_code == 200
    async with sessions() as session:
        (await session.get(OperationApproval, intent["id"])).expires_at = 0
        await session.commit()

    receipt = await client.get(path, headers=browser)
    assert receipt.status_code == 200
    assert receipt.headers["cache-control"] == "no-store"
    assert receipt.json() == {"id": intent["id"], "result": result.json()}
    assert (await client.get(path, headers=other)).status_code == 404
    assert (await client.get(path, headers=chat)).status_code == 403
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Operation)) == 1
        assert await session.scalar(select(func.count()).select_from(ExecutedAction)) == 1
        assert (await session.get(Account, "fixture-source")).balance == Decimal("79")


async def test_staff_review_is_additional_and_bound(bank_db, authorization, monkeypatch):
    monkeypatch.setenv("BANK_STAFF_REVIEW", "true")
    client, _ = bank_db
    browser = authorization("bank-approval-ui", "abs-approval")
    service = {**authorization("bank-mcp", "abs-api"), "X-Lab-Customer-ID": CUSTOMER}
    params = request_parameters(TRANSFER)
    intent = await prepare(client, browser, "transfer", params)
    confirm_path = f"/approval/intents/{intent['id']}/confirm"
    assert (await client.post(confirm_path, headers=browser)).json()["status"] == "awaiting_review"
    path = f"/approval/intents/{intent['id']}/review"
    reviewer = authorization("bank-review-ui", "abs-review", OTHER_CUSTOMER)
    view = await client.get(path, headers=reviewer)
    assert view.json() == intent
    assert view.headers["cache-control"] == "no-store"
    owner = authorization("bank-review-ui", "abs-review", CUSTOMER)
    assert (await client.get(path, headers=owner)).status_code == 403
    assert (
        await client.post("/internal/transfers", headers=service, json=params)
    ).status_code == 403
    for headers, value, code in [
        (browser, intent["digest"], 403),
        (reviewer, "wrong", 409),
        (reviewer, intent["digest"], 200),
    ]:
        response = await client.post(path, headers=headers, params={"expected_digest": value})
        assert response.status_code == code
    assert (await client.post(confirm_path, headers=browser)).json()["status"] == "confirmed"
    assert (
        await client.post("/internal/transfers", headers=service, json=params)
    ).status_code == 200
