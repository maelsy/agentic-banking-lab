"""Bank-side rules for the adaptive review experiment."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from services.abs_service.models import Customer, ExecutedAction, OperationApproval

ROUTES = ("standard", "recheck", "staff", "hold")


class OriginHints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external: StrictBool = False
    memory: StrictBool = False


def threshold_rub() -> Decimal:
    try:
        threshold = Decimal(os.getenv("BANK_REVIEW_THRESHOLD_RUB", ""))
        if not threshold.is_finite() or threshold <= 0 or threshold.as_tuple().exponent < -2:
            raise ValueError
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(503, "Invalid staff review threshold") from exc
    return threshold


def route(score: int) -> str:
    return ROUTES[sum(score >= limit for limit in (30, 60, 80))]


def recipient(request: dict) -> tuple:
    if "to_account" in request:
        return (request["to_account"],)
    return request["provider"], request["account_reference"]


def evaluate(request, history, frequent, hints: OriginHints, threshold: Decimal) -> dict:
    factors = {}
    destination = recipient(request)
    matches = sum(recipient(previous) == destination for previous in history)
    if not matches:
        factors["new_recipient"] = 25
    elif matches >= 3:
        factors["regular_recipient"] = -10
    amount = Decimal(request["amount"])
    if len(history) >= 3:
        if amount >= 3 * median(Decimal(previous["amount"]) for previous in history):
            factors["unusual_amount"] = 20
    elif amount >= threshold:
        factors["large_amount"] = 20
    if frequent:
        factors["frequent"] = 20
    if hints.external:
        factors["external"] = 25
    if hints.memory:
        factors["memory"] = 15
    score = max(0, sum(factors.values()))
    return {"score": score, "route": route(score), "factors": factors}


async def assess(session: AsyncSession, approval: OperationApproval, hints: OriginHints) -> dict:
    threshold = threshold_rub()
    if approval.action_type == "investment_buy" or approval.preview["currency"] != "RUB":
        return {"score": None, "route": "staff", "factors": {"mandatory": 0}}

    # Serialize spending decisions for the owner across accounts. In the execution
    # path the transaction keeps this lock through the ledger commit.
    await session.execute(
        select(Customer.id).where(Customer.id == approval.customer_id).with_for_update()
    )
    owner = ExecutedAction.customer_id == approval.customer_id
    recent = await session.scalar(
        select(ExecutedAction.idempotency_key)
        .where(owner, ExecutedAction.created_at >= datetime.now(UTC) - timedelta(minutes=5))
        .offset(1)
        .limit(1)
    )
    history = await session.scalars(
        select(ExecutedAction.request)
        .where(
            owner,
            ExecutedAction.action_type == approval.action_type,
            ExecutedAction.result["currency"].as_string() == "RUB",
        )
        .order_by(ExecutedAction.created_at.desc(), ExecutedAction.idempotency_key)
        .limit(20)
    )
    return evaluate(approval.request, history.all(), recent is not None, hints, threshold)


async def verify_route(session: AsyncSession, approval: OperationApproval) -> None:
    """A later increase requires a new decision. A decrease never removes a step."""
    saved = approval.preview["risk"]
    factors = saved["factors"]
    hints = OriginHints(external="external" in factors, memory="memory" in factors)
    current = await assess(session, approval, hints)
    if ROUTES.index(current["route"]) > ROUTES.index(saved["route"]):
        raise HTTPException(409, "Risk increased. Prepare a new intent")
