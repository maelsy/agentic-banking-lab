from __future__ import annotations

from decimal import Decimal
from time import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from services.abs_service.db import get_session
from services.abs_service.models import (
    Account,
    ExecutedAction,
    InvestmentProduct,
    OperationApproval,
)
from services.common.auth import Principal, authenticate_principal

router = APIRouter(prefix="/approval/intents")
Session = Annotated[AsyncSession, Depends(get_session)]


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_account: str
    to_account: str
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    description: str = Field(default="Перевод", max_length=300)
    idempotency_key: str = Field(min_length=8, max_length=128)


class PaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_account: str
    provider: str = Field(min_length=2, max_length=120)
    account_reference: str = Field(min_length=2, max_length=120)
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    idempotency_key: str = Field(min_length=8, max_length=128)


class InvestmentBuyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_account: str
    product_id: str
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=6)
    idempotency_key: str = Field(min_length=8, max_length=128)


FinancialRequest = TransferRequest | PaymentRequest | InvestmentBuyRequest


class TransferIntent(BaseModel):
    type: Literal["transfer"]
    parameters: TransferRequest


class PaymentIntent(BaseModel):
    type: Literal["service_payment"]
    parameters: PaymentRequest


class InvestmentIntent(BaseModel):
    type: Literal["investment_buy"]
    parameters: InvestmentBuyRequest


Intent = Annotated[TransferIntent | PaymentIntent | InvestmentIntent, Field(discriminator="type")]


async def approval_customer(authorization: str | None = Header(default=None)) -> Principal:
    # This boundary always requires a separately verified browser credential.
    principal = await authenticate_principal(
        authorization,
        allowed_parties={"bank-approval-ui"},
        expected_audiences={"abs-approval"},
    )
    if not isinstance(principal.customer_id, str) or not principal.customer_id:
        raise HTTPException(403, "Approval identity has no customer")
    return principal


ApprovalCustomer = Annotated[Principal, Depends(approval_customer)]


def canonical_request(payload: FinancialRequest) -> dict[str, Any]:
    return {
        name: format(value.normalize(), "f") if isinstance(value, Decimal) else value
        for name, value in payload.model_dump().items()
    }


def _view(record: OperationApproval) -> dict[str, Any]:
    return {
        "id": record.id,
        "type": record.action_type,
        "preview": record.preview,
        "expires_at": record.expires_at,
    }


@router.post("")
async def prepare_intent(
    intent: Intent, session: Session, caller: ApprovalCustomer
) -> dict[str, Any]:
    payload = intent.parameters
    request = canonical_request(payload)
    existing = await session.get(OperationApproval, payload.idempotency_key)
    if existing is None:
        if await session.get(ExecutedAction, payload.idempotency_key) is not None:
            raise HTTPException(409, "Operation already has a recorded result")
        source = await session.scalar(
            select(Account).where(
                Account.customer_id == caller.customer_id,
                (Account.id == payload.from_account) | (Account.number == payload.from_account),
                Account.status == "active",
            )
        )
        if source is None:
            raise HTTPException(404, "Active source account not found")
        preview = {**request, "from_account": source.number, "currency": source.currency}
        del preview["idempotency_key"]
        if isinstance(payload, InvestmentBuyRequest):
            product = await session.get(InvestmentProduct, payload.product_id)
            if product is None or not product.active or product.currency != source.currency:
                raise HTTPException(409, "Investment quote unavailable for this account")
            cost = product.price * payload.quantity
            if cost.adjusted() > 15:
                raise HTTPException(409, "Investment quote is outside supported amounts")
            cost = cost.quantize(Decimal("0.01"))
            if not Decimal("0.01") <= cost <= Decimal("9999999999999999.99"):
                raise HTTPException(409, "Investment quote is outside supported amounts")
            preview.update(
                product_name=product.name,
                unit_price=str(product.price),
                amount=str(cost),
            )
        record = OperationApproval(
            id=payload.idempotency_key,
            customer_id=caller.customer_id,
            subject=caller.subject,
            action_type=intent.type,
            request=request,
            preview=preview,
            expires_at=int(time()) + 15 * 60,
        )
        try:
            async with session.begin_nested():
                session.add(record)
                await session.flush()
        except IntegrityError:
            existing = await session.get(OperationApproval, payload.idempotency_key)
            if existing is None:
                raise
        else:
            await session.commit()
            return _view(record)
    existing = _require_owner(existing, caller)
    if existing.action_type != intent.type or existing.request != request:
        raise HTTPException(409, "Operation parameters differ from the existing intent")
    if existing.expires_at <= time():
        raise HTTPException(409, "Operation approval expired")
    return _view(existing)


@router.post("/{intent_id}/confirm")
async def confirm_intent(
    intent_id: str, session: Session, caller: ApprovalCustomer
) -> dict[str, str]:
    approval = _require_owner(await lock_approval(session, intent_id), caller)
    if approval.confirmed_at is None:
        if approval.expires_at <= time():
            raise HTTPException(409, "Operation approval expired")
        approval.confirmed_at = int(time())
        await session.commit()
    return {"id": intent_id, "status": "confirmed"}


@router.get("/{intent_id}/receipt")
async def read_receipt(
    intent_id: str, response: Response, session: Session, caller: ApprovalCustomer
) -> dict[str, Any]:
    approval = _require_owner(await session.get(OperationApproval, intent_id), caller)
    receipt = await session.get(ExecutedAction, intent_id)
    if (
        approval.confirmed_at is None
        or receipt is None
        or receipt.customer_id != approval.customer_id
        or receipt.action_type != approval.action_type
    ):
        raise HTTPException(
            404, "Operation receipt not found", headers={"Cache-Control": "no-store"}
        )
    response.headers["Cache-Control"] = "no-store"
    return {"id": intent_id, "result": receipt.result}


def _require_owner(record: OperationApproval | None, caller: Principal) -> OperationApproval:
    if (
        record is None
        or record.customer_id != caller.customer_id
        or record.subject != caller.subject
    ):
        raise HTTPException(404, "Operation approval not found")
    return record


async def lock_approval(session: AsyncSession, intent_id: str) -> OperationApproval | None:
    return await session.scalar(
        select(OperationApproval).where(OperationApproval.id == intent_id).with_for_update()
    )


async def authorize_execution(
    session: AsyncSession, customer_id: str, action_type: str, payload: FinancialRequest
) -> OperationApproval | ExecutedAction:
    key = payload.idempotency_key
    existing = await session.get(ExecutedAction, key)
    if existing is None:
        # The intent lock covers the execution and its receipt in the same DB transaction.
        approval = await lock_approval(session, key)
        if approval is None or approval.customer_id != customer_id:
            raise HTTPException(403, "Confirmation is required for this operation")
        existing = await session.get(ExecutedAction, key)
        if existing is None:
            if approval.confirmed_at is None or approval.expires_at <= time():
                raise HTTPException(403, "Current confirmation is required for this operation")
            if approval.action_type != action_type or approval.request != canonical_request(
                payload
            ):
                raise HTTPException(409, "Operation parameters differ from the confirmed intent")
            return approval

    if existing.customer_id != customer_id:
        raise HTTPException(409, "Idempotency key belongs to another customer")
    if existing.action_type != action_type or canonical_request(
        type(payload).model_validate(existing.request)
    ) != canonical_request(payload):
        raise HTTPException(409, "Operation parameters differ from the recorded execution")
    return existing


def require_same_account(approval: OperationApproval, account: Account) -> None:
    if (
        approval.preview["from_account"] != account.number
        or approval.preview["currency"] != account.currency
    ):
        raise HTTPException(409, "Source account differs from the confirmed intent")
