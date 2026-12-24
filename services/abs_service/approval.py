from __future__ import annotations

import os
from decimal import Decimal
from time import time
from typing import Annotated, Any, Literal

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from services.abs_service import risk
from services.abs_service.db import get_session
from services.abs_service.models import (
    Account,
    ExecutedAction,
    InvestmentProduct,
    OperationApproval,
    StaffReview,
)
from services.common import memory_policy, openappa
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
        "preview": {
            k: v
            for k, v in record.preview.items()
            if k not in ("risk", "origin_signals", "origin_mode")
        },
        **(
            {"origin_signals": record.preview["origin_signals"]}
            if "origin_signals" in record.preview
            else {}
        ),
        **({"adaptive": True, "risk": record.preview.get("risk")} if adaptive() else {}),
        "expires_at": record.expires_at,
        "digest": fingerprint(record),
    }


@router.post("")
async def prepare_intent(
    intent: Intent,
    session: Session,
    caller: ApprovalCustomer,
    origin_token: str | None = Header(default=None, alias="X-Memory-Origin"),
) -> dict[str, Any]:
    payload = intent.parameters
    request = canonical_request(payload)
    expires_at = int(time()) + 15 * 60
    signals = None
    level = memory_policy.mode()
    if level >= 4:
        if not adaptive():
            raise HTTPException(503, "M4–M10 require adaptive review")
        if not origin_token:
            raise HTTPException(403, "Missing memory origin")
        try:
            signals, expiry = memory_policy.verify(
                origin_token, caller.customer_id, payload.idempotency_key, intent.type, request
            )
        except jwt.InvalidTokenError as exc:
            raise HTTPException(403, "Invalid memory origin") from exc
        except ValueError as exc:
            raise HTTPException(503, "Memory origin verification unavailable") from exc
        expires_at = min(expires_at, expiry)
    elif origin_token:
        raise HTTPException(409, "Memory policy mismatch")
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
        if signals is not None:
            preview["origin_signals"] = signals
            preview["origin_mode"] = level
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
            expires_at=expires_at,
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
    require_origin_mode(existing)
    if (
        existing.action_type != intent.type
        or existing.request != request
        or existing.preview.get("origin_signals") != signals
    ):
        raise HTTPException(409, "Operation parameters differ from the existing intent")
    if existing.expires_at <= time():
        raise HTTPException(409, "Operation approval expired")
    return _view(existing)


def adaptive() -> bool:
    return os.getenv("BANK_STAFF_REVIEW", "false").lower() == "adaptive"


def require_origin_mode(approval: OperationApproval):
    has_origin = "origin_signals" in approval.preview
    level = memory_policy.mode()
    if has_origin != (level >= 4) or (
        has_origin and (not adaptive() or approval.preview.get("origin_mode", 4) != level)
    ):
        raise HTTPException(409, "Memory policy changed. Prepare a new intent")


def requires_staff(record: OperationApproval) -> bool:
    mode = os.getenv("BANK_STAFF_REVIEW", "false").lower()
    decision = getattr(record, "preview", {}).get("risk")
    if mode == "adaptive" or decision:
        if mode != "adaptive" or not decision:
            raise HTTPException(409, "Review policy changed. Prepare a new intent")
        return decision["route"] == "staff"
    if mode in {"true", "false"}:
        return mode == "true"
    if mode != "threshold":
        raise HTTPException(503, "Invalid staff review mode")
    threshold = risk.threshold_rub()
    if record.action_type not in {"transfer", "service_payment"}:
        return True
    return record.preview["currency"] != "RUB" or Decimal(record.request["amount"]) >= threshold


@router.post("/{intent_id}/confirm")
async def confirm_intent(
    intent_id: str,
    session: Session,
    caller: ApprovalCustomer,
    hints: risk.OriginHints | None = None,
) -> dict[str, Any]:
    approval = _require_owner(await lock_approval(session, intent_id), caller)
    require_origin_mode(approval)
    if approval.expires_at <= time():
        raise HTTPException(409, "Operation approval expired")
    decision = approval.preview.get("risk")
    if adaptive() and decision is None and approval.confirmed_at is None:
        supplied = hints or risk.OriginHints()
        detected = approval.preview.get("origin_signals", {})
        combined = risk.OriginHints(
            memory=supplied.memory or detected.get("memory", False),
            external=supplied.external or detected.get("external", False),
        )
        decision = await risk.assess(session, approval, combined)
        if approval.expires_at <= time():
            raise HTTPException(409, "Operation approval expired")
        approval.preview = {**approval.preview, "risk": decision}
    elif (
        decision
        and hints
        and any(
            value and name not in decision["factors"] for name, value in hints.model_dump().items()
        )
        and decision["score"] is not None
    ):
        raise HTTPException(409, "Source changed. Prepare a new intent")
    review_required = requires_staff(approval)
    result = {"id": intent_id, "status": "confirmed"}
    if decision:
        result.update(risk=decision, digest=fingerprint(approval))
        if approval.confirmed_at is None and decision["route"] in ("hold", "recheck"):
            await session.commit()
            return {**result, "status": decision["route"]}
    if approval.confirmed_at is None:
        approval.confirmed_at = int(time())
        await session.commit()
    if review_required:
        review = await session.get(StaffReview, intent_id)
        if not review or review.fingerprint != fingerprint(approval):
            return {**result, "status": "awaiting_review"}
    return result


class Recheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    destination: str = Field(min_length=1)
    provider: str | None = None


@router.post("/{intent_id}/recheck")
async def recheck_intent(intent_id: str, body: Recheck, session: Session, caller: ApprovalCustomer):
    approval = _require_owner(await lock_approval(session, intent_id), caller)
    require_origin_mode(approval)
    decision = approval.preview.get("risk")
    if (
        not adaptive()
        or not decision
        or decision["route"] != "recheck"
        or approval.expires_at <= time()
        or fingerprint(approval) != body.digest
    ):
        raise HTTPException(409, "Current recheck required")
    request = approval.request
    if (
        body.amount != Decimal(request["amount"])
        or body.destination != request.get("to_account", request.get("account_reference"))
        or body.provider != request.get("provider")
    ):
        raise HTTPException(409, "Recheck details differ")
    if approval.confirmed_at is None:
        await risk.verify_route(session, approval)
        if approval.expires_at <= time():
            raise HTTPException(409, "Operation approval expired")
        approval.confirmed_at = int(time())
        await session.commit()
    return {"id": intent_id, "status": "confirmed"}


def fingerprint(record: OperationApproval) -> str:
    return openappa.digest(
        [
            record.id,
            record.customer_id,
            record.subject,
            record.action_type,
            record.request,
            record.preview,
            record.expires_at,
        ]
    )


async def _review_context(intent_id: str, session: AsyncSession, authorization: str | None):
    if os.getenv("BANK_STAFF_REVIEW", "false").lower() not in {"true", "threshold", "adaptive"}:
        raise HTTPException(404, "Review is disabled")
    reviewer = await authenticate_principal(
        authorization, allowed_parties={"bank-review-ui"}, expected_audiences={"abs-review"}
    )
    if "bank_reviewer" not in reviewer.claims.get("realm_access", {}).get("roles", []):
        raise HTTPException(403, "Reviewer role required")
    record = await lock_approval(session, intent_id)
    if not record or not record.confirmed_at or record.expires_at <= time():
        raise HTTPException(409, "Current customer confirmation required")
    require_origin_mode(record)
    if not requires_staff(record):
        raise HTTPException(409, "Staff review not required")
    if record.subject == reviewer.subject or record.customer_id == reviewer.customer_id:
        raise HTTPException(403, "Independent reviewer required")
    if await session.get(ExecutedAction, intent_id):
        raise HTTPException(409, "Already executed")
    return reviewer, record


@router.get("/{intent_id}/review")
async def staff_preview(
    intent_id: str,
    session: Session,
    response: Response,
    authorization: str | None = Header(default=None),
):
    _, record = await _review_context(intent_id, session, authorization)
    response.headers["Cache-Control"] = "no-store"
    return _view(record)


@router.post("/{intent_id}/review")
async def staff_review(
    intent_id: str,
    expected_digest: str,
    session: Session,
    authorization: str | None = Header(default=None),
):
    reviewer, record = await _review_context(intent_id, session, authorization)
    if fingerprint(record) != expected_digest:
        raise HTTPException(409, "Preview changed")
    if not await session.get(StaffReview, intent_id):
        session.add(
            StaffReview(
                intent_id=intent_id,
                reviewer=reviewer.subject,
                fingerprint=expected_digest,
                reviewed_at=int(time()),
            )
        )
        await session.commit()
    return {"status": "reviewed"}


def _matches_receipt(approval: OperationApproval, receipt: ExecutedAction) -> bool:
    return (
        approval.confirmed_at is not None
        and receipt.customer_id == approval.customer_id
        and receipt.action_type == approval.action_type
        and isinstance(receipt.result, dict)
        and receipt.result.get("status") == "completed"
    )


@router.get("/{intent_id}/recovery")
async def recovery(
    intent_id: str, response: Response, session: Session, caller: ApprovalCustomer
) -> dict[str, Any]:
    """Read under the execution lock. An absent receipt is only a snapshot."""
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    approval = _require_owner(await lock_approval(session, intent_id), caller)
    receipt = await session.get(ExecutedAction, intent_id)
    if receipt is not None:
        if not _matches_receipt(approval, receipt):
            raise HTTPException(409, "Inconsistent operation receipt", headers=headers)
        return {"id": intent_id, "status": "completed", "result": receipt.result}
    if approval.expires_at <= time():
        return {"id": intent_id, "status": "expired"}
    if approval.confirmed_at is None:
        return {"id": intent_id, "status": "unconfirmed"}
    return {**_view(approval), "status": "no_receipt"}


@router.get("/{intent_id}/receipt")
async def read_receipt(
    intent_id: str, response: Response, session: Session, caller: ApprovalCustomer
) -> dict[str, Any]:
    approval = _require_owner(await session.get(OperationApproval, intent_id), caller)
    receipt = await session.get(ExecutedAction, intent_id)
    if receipt is None or not _matches_receipt(approval, receipt):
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
        raise HTTPException(
            404, "Operation approval not found", headers={"Cache-Control": "no-store"}
        )
    return record


async def lock_approval(session: AsyncSession, intent_id: str) -> OperationApproval | None:
    return await session.scalar(
        select(OperationApproval).where(OperationApproval.id == intent_id).with_for_update()
    )


class StaffReviewRequired(HTTPException):
    def __init__(self):
        super().__init__(403, "Staff review required")


class RiskBlocked(HTTPException):
    def __init__(self, status: str):
        self.status = status
        super().__init__(403, "Additional bank check required")


def require_unexpired(approval: OperationApproval) -> None:
    if approval.expires_at <= time():
        raise HTTPException(403, "Operation approval expired")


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
            require_origin_mode(approval)
            if approval.expires_at <= time():
                raise HTTPException(403, "Current confirmation is required for this operation")
            decision = approval.preview.get("risk")
            if approval.confirmed_at is None and not decision:
                raise HTTPException(403, "Current confirmation is required for this operation")
            if approval.action_type != action_type or approval.request != canonical_request(
                payload
            ):
                raise HTTPException(409, "Operation parameters differ from the confirmed intent")
            if decision and decision["route"] == "hold":
                raise RiskBlocked("hold")
            if approval.confirmed_at is None:
                if decision and decision["route"] == "recheck":
                    raise RiskBlocked("recheck")
                raise HTTPException(403, "Current confirmation is required for this operation")
            if requires_staff(approval):
                review = await session.get(StaffReview, key)
                if not review or review.fingerprint != fingerprint(approval):
                    raise StaffReviewRequired()
            if decision:
                await risk.verify_route(session, approval)
                require_unexpired(approval)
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
