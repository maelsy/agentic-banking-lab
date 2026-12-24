"""Shared mode selection and short-lived evidence for a single bank form."""

import os
from decimal import Decimal, InvalidOperation
from time import time

import jwt

from services.common.openappa import digest


def mode() -> int:
    setting = os.getenv("MEMORY_POLICY_MODE", "M0")
    if setting not in ("M0", "M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9", "M10"):
        raise ValueError("Invalid MEMORY_POLICY_MODE")
    return int(setting[1:])


def _secret() -> str:
    key = os.getenv("MEMORY_ORIGIN_SECRET", "")
    if len(key.encode()) < 32:
        raise ValueError("M4–M10 require a dedicated MEMORY_ORIGIN_SECRET of at least 32 bytes")
    return key


def _binding(owner, key, action, fields):
    values = dict(fields)
    values.pop("idempotency_key", None)
    if action == "transfer":
        values.setdefault("description", "Перевод")
    numeric = "quantity" if action == "investment_buy" else "amount"
    try:
        number = Decimal(str(values[numeric]))
    except InvalidOperation as exc:
        raise ValueError("Invalid action number") from exc
    if not number.is_finite() or number <= 0 or not -6 <= number.adjusted() < 18:
        raise ValueError("Unsupported action number")
    values[numeric] = format(number.normalize(), "f")
    return digest([owner, key, action, values])


def offer(owner, conversation, record_id, destination):
    now = int(time())
    return jwt.encode(
        dict(
            iss="memory-service",
            aud="memory-selection",
            iat=now,
            exp=now + 900,
            sub=digest([mode(), owner, conversation, destination]),
            record=record_id,
        ),
        _secret(),
        algorithm="HS256",
    )


def selected_record(token, owner, conversation, destination):
    claims = jwt.decode(
        token,
        _secret(),
        algorithms=["HS256"],
        issuer="memory-service",
        audience="memory-selection",
        options={"require": ["iat", "exp", "sub", "record"]},
    )
    if claims["sub"] != digest([mode(), owner, conversation, destination]):
        raise jwt.InvalidTokenError("Selection mismatch")
    return claims["record"]


def issue(owner, key, action, fields, signals, expiry):
    now = int(time())
    return jwt.encode(
        {
            "iss": "memory-service",
            "aud": "abs-memory-origin",
            "iat": now,
            "exp": min(now + 900, int(expiry)),
            "sub": _binding(owner, key, action, fields),
            "mode": mode(),
            "signals": signals,
        },
        _secret(),
        algorithm="HS256",
    )


def verify(token, owner, key, action, fields):
    claims = jwt.decode(
        token,
        _secret(),
        algorithms=["HS256"],
        issuer="memory-service",
        audience="abs-memory-origin",
        options={"require": ["iat", "exp", "sub", "signals"]},
    )
    signals = claims["signals"]
    if (
        claims["sub"] != _binding(owner, key, action, fields)
        or claims.get("mode") != mode()
        or not isinstance(signals, dict)
        or set(signals) != {"memory", "external"}
        or any(type(flag) is not bool for flag in signals.values())
        or (signals["external"] and not signals["memory"])
    ):
        raise jwt.InvalidTokenError("Invalid memory origin")
    return signals, claims["exp"]
