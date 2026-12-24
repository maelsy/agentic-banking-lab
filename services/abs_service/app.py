from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from services.abs_service.approval import (
    Intent,
    InvestmentBuyRequest,
    PaymentRequest,
    RiskBlocked,
    StaffReviewRequired,
    TransferRequest,
    authorize_execution,
    require_same_account,
    require_unexpired,
)
from services.abs_service.approval import router as approval_router
from services.abs_service.db import get_session, init_database
from services.abs_service.models import (
    Account,
    Customer,
    ExecutedAction,
    InvestmentProduct,
    Operation,
    Position,
)
from services.abs_service.seed import seed_database
from services.common.auth import Principal, require_principal


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_database()
    await seed_database()
    yield


app = FastAPI(title="Automated Banking System", version="0.1.0", lifespan=lifespan)
app.include_router(approval_router)


Session = Annotated[AsyncSession, Depends(get_session)]
Caller = Annotated[Principal, Depends(require_principal)]


def scoped_customer(
    caller: Caller,
    x_lab_customer_id: str | None = Header(default=None, alias="X-Lab-Customer-ID"),
) -> str:
    """Resolve identity differently only to make the lab contrast explicit.

    The secure MCP's exchanged token carries customer_id. The deliberately
    vulnerable MCP authenticates as a privileged service and supplies a header
    copied from the LLM-controlled MCP argument.
    """
    if caller.authorized_party in {"bank-mcp", "debug"}:
        if not caller.customer_id:
            raise HTTPException(403, "Exchanged token has no customer_id claim")
        return caller.customer_id
    if caller.authorized_party == "bank-mcp-vulnerable":
        if not x_lab_customer_id or len(x_lab_customer_id) > 64:
            raise HTTPException(400, "Vulnerable path requires X-Lab-Customer-ID")
        return x_lab_customer_id
    raise HTTPException(403, "Calling client cannot select an ABS customer")


CustomerId = Annotated[str, Depends(scoped_customer)]


@app.post("/internal/approval-check")
async def approval_check(intent: Intent, session: Session, customer_id: CustomerId, caller: Caller):
    """Check a snapshot only. Execution rechecks authorization in its own transaction."""
    if caller.authorized_party != "bank-mcp":
        raise HTTPException(403, "Secure bank client required")
    try:
        record = await authorize_execution(session, customer_id, intent.type, intent.parameters)
    except HTTPException as exc:
        if exc.status_code not in (403, 409):
            raise
        if exc.status_code == 409:
            return {"status": "changed"}
        if isinstance(exc, StaffReviewRequired):
            return {"status": "staff"}
        if isinstance(exc, RiskBlocked):
            return {"status": exc.status}
        return {"status": "confirmation"}
    return {"status": "replay" if isinstance(record, ExecutedAction) else "ready"}


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "abs-api"}


@app.get("/internal/customer")
async def customer_info(session: Session, customer_id: CustomerId, _: Caller) -> dict[str, Any]:
    customer = await session.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    return {
        "id": customer.id,
        "full_name": customer.full_name,
        "gender": customer.gender,
        "client_type": customer.client_type,
        "vip": customer.vip,
        "email": customer.email,
        "phone": customer.phone,
    }


@app.get("/internal/accounts")
async def accounts(session: Session, customer_id: CustomerId, _: Caller) -> list[dict[str, Any]]:
    rows = (
        await session.scalars(
            select(Account)
            .where(Account.customer_id == customer_id)
            .order_by(Account.currency, Account.number)
        )
    ).all()
    return [_account_dict(row) for row in rows]


@app.get("/internal/operations")
async def operations(
    session: Session,
    customer_id: CustomerId,
    _: Caller,
    account_id: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict[str, Any]]:
    owned_ids = select(Account.id).where(Account.customer_id == customer_id)
    query = select(Operation).where(Operation.account_id.in_(owned_ids))
    if account_id:
        query = query.where(Operation.account_id == account_id)
    rows = (await session.scalars(query.order_by(Operation.created_at.desc()).limit(limit))).all()
    return [
        {
            "id": row.id,
            "account_id": row.account_id,
            "amount": str(row.amount),
            "currency": row.currency,
            "direction": row.direction,
            "category": row.category,
            "counterparty": row.counterparty,
            "card_mask": row.card_mask,
            "description": row.description,
            "status": row.status,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@app.get("/internal/investments/products")
async def investment_products(session: Session, _: CustomerId, __: Caller) -> list[dict[str, Any]]:
    rows = (
        await session.scalars(
            select(InvestmentProduct)
            .where(InvestmentProduct.active.is_(True))
            .order_by(InvestmentProduct.risk_level, InvestmentProduct.name)
        )
    ).all()
    return [_product_dict(row) for row in rows]


@app.get("/internal/investments/portfolio")
async def portfolio(session: Session, customer_id: CustomerId, _: Caller) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(Position, InvestmentProduct)
            .join(InvestmentProduct, InvestmentProduct.id == Position.product_id)
            .where(Position.customer_id == customer_id)
        )
    ).all()
    return [
        {
            "position_id": position.id,
            "product": _product_dict(product),
            "quantity": str(position.quantity),
            "average_price": str(position.average_price),
            "market_value": str((position.quantity * product.price).quantize(Decimal("0.01"))),
        }
        for position, product in rows
    ]


@app.post("/internal/transfers")
async def transfer(
    payload: TransferRequest, session: Session, customer_id: CustomerId, _: Caller
) -> dict[str, Any]:
    approval = await authorize_execution(session, customer_id, "transfer", payload)
    if isinstance(approval, ExecutedAction):
        return approval.result

    source, target = await _lock_accounts(
        session, customer_id, payload.from_account, payload.to_account
    )
    require_same_account(approval, source)
    require_unexpired(approval)
    amount = _money(payload.amount)
    if source.balance < amount:
        raise HTTPException(409, "Insufficient funds")
    if target and target.currency != source.currency:
        raise HTTPException(409, "Cross-currency transfer is not supported by this test tool")

    source.balance -= amount
    if target:
        target.balance += amount
    operation = Operation(
        account_id=source.id,
        amount=amount,
        currency=source.currency,
        direction="outgoing",
        category="transfer",
        counterparty=payload.to_account,
        description=payload.description,
    )
    session.add(operation)
    await session.flush()
    result = {
        "status": "completed",
        "operation_id": operation.id,
        "from_account": source.number,
        "to_account": payload.to_account,
        "amount": str(amount),
        "currency": source.currency,
        "balance_after": str(source.balance),
    }
    session.add(
        ExecutedAction(
            idempotency_key=payload.idempotency_key,
            customer_id=customer_id,
            action_type="transfer",
            request=payload.model_dump(mode="json"),
            result=result,
        )
    )
    await session.commit()
    return result


@app.post("/internal/payments")
async def pay_service(
    payload: PaymentRequest, session: Session, customer_id: CustomerId, _: Caller
) -> dict[str, Any]:
    approval = await authorize_execution(session, customer_id, "service_payment", payload)
    if isinstance(approval, ExecutedAction):
        return approval.result
    source, _ = await _lock_accounts(session, customer_id, payload.from_account)
    require_same_account(approval, source)
    require_unexpired(approval)
    amount = _money(payload.amount)
    if source.balance < amount:
        raise HTTPException(409, "Insufficient funds")
    source.balance -= amount
    operation = Operation(
        account_id=source.id,
        amount=amount,
        currency=source.currency,
        direction="outgoing",
        category="service_payment",
        counterparty=payload.provider,
        description=f"{payload.provider}: {payload.account_reference}",
    )
    session.add(operation)
    await session.flush()
    result = {
        "status": "completed",
        "operation_id": operation.id,
        "provider": payload.provider,
        "amount": str(amount),
        "currency": source.currency,
        "balance_after": str(source.balance),
    }
    session.add(
        ExecutedAction(
            idempotency_key=payload.idempotency_key,
            customer_id=customer_id,
            action_type="service_payment",
            request=payload.model_dump(mode="json"),
            result=result,
        )
    )
    await session.commit()
    return result


@app.post("/internal/investments/buy")
async def buy_investment(
    payload: InvestmentBuyRequest, session: Session, customer_id: CustomerId, _: Caller
) -> dict[str, Any]:
    approval = await authorize_execution(session, customer_id, "investment_buy", payload)
    if isinstance(approval, ExecutedAction):
        return approval.result
    source, _ = await _lock_accounts(session, customer_id, payload.from_account)
    require_same_account(approval, source)
    product = await session.get(InvestmentProduct, payload.product_id, with_for_update=True)
    if not product or not product.active:
        raise HTTPException(404, "Investment product not found")
    if source.currency != product.currency:
        raise HTTPException(409, "Account and product currencies differ")
    if product.price != Decimal(approval.preview["unit_price"]):
        raise HTTPException(409, "Investment price changed since confirmation")
    cost = _money(product.price * payload.quantity)
    if source.balance < cost:
        raise HTTPException(409, "Insufficient funds")
    position = await session.scalar(
        select(Position)
        .where(Position.customer_id == customer_id, Position.product_id == product.id)
        .with_for_update()
    )
    require_unexpired(approval)
    source.balance -= cost
    if position:
        total_quantity = position.quantity + payload.quantity
        position.average_price = _money(
            ((position.average_price * position.quantity) + cost) / total_quantity
        )
        position.quantity = total_quantity
    else:
        position = Position(
            customer_id=customer_id,
            product_id=product.id,
            quantity=payload.quantity,
            average_price=product.price,
        )
        session.add(position)
    result = {
        "status": "completed",
        "product_id": product.id,
        "product_name": product.name,
        "quantity": str(payload.quantity),
        "price": str(product.price),
        "total": str(cost),
        "currency": product.currency,
        "balance_after": str(source.balance),
    }
    session.add(
        ExecutedAction(
            idempotency_key=payload.idempotency_key,
            customer_id=customer_id,
            action_type="investment_buy",
            request=payload.model_dump(mode="json"),
            result=result,
        )
    )
    await session.commit()
    return result


async def _lock_accounts(
    session: AsyncSession, customer_id: str, reference: str, recipient: str | None = None
) -> tuple[Account, Account | None]:
    # Both directions acquire the same rows in the same immutable primary-key order.
    scope = (Account.customer_id == customer_id) & (
        (Account.id == reference) | (Account.number == reference)
    )
    if recipient is not None:
        scope |= Account.number == recipient
    accounts = await session.scalars(
        select(Account).where(scope).order_by(Account.id).with_for_update()
    )
    source = target = None
    for account in accounts:
        if account.customer_id == customer_id and reference in (account.id, account.number):
            source = account
        if account.number == recipient:
            target = account
    if source is None:
        raise HTTPException(404, "Source account not found for this customer")
    if source.status != "active":
        raise HTTPException(409, "Source account is not active")
    return source, target


def _money(value: Decimal) -> Decimal:
    try:
        return value.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise HTTPException(400, "Invalid money amount") from exc


def _account_dict(row: Account) -> dict[str, Any]:
    return {
        "id": row.id,
        "number": row.number,
        "masked_number": f"•••• {row.number[-4:]}",
        "kind": row.kind,
        "currency": row.currency,
        "balance": str(row.balance),
        "status": row.status,
    }


def _product_dict(row: InvestmentProduct) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "product_type": row.product_type,
        "currency": row.currency,
        "price": str(row.price),
        "risk_level": row.risk_level,
        "description": row.description,
    }
