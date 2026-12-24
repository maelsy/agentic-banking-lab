"""Evaluate isolated, typed data flows with OpenAPPA's offline replay engine."""

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import perf_counter

import httpx

from services.common import audit

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "appa.toml"
FLOW = ContextVar("flow", default=None)
FORM = ContextVar("form", default=None)
FINANCIAL = {
    "create_transfer": "transfer",
    "pay_service": "service_payment",
    "buy_investment_product": "investment_buy",
}
MESSAGES = {
    "hold": "Банк приостановил поручение. Обратитесь к сотруднику банка.",
    "recheck": "Повторно сверьте сумму и реквизиты в форме банка.",
    "staff": "Поручение ожидает проверки сотрудником.",
    "confirmation": "Нет действующего подтверждения клиента. Проверьте поручение.",
    "changed": "Условия поручения изменились. Оформите и подтвердите его заново.",
    "unavailable": "Не удалось проверить статус поручения. Проверьте квитанцию перед повтором.",
}


class PolicyBlocked(ValueError):
    """The local policy denied a call without a bank refusal."""


class ApprovalBlocked(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(MESSAGES[status])


logger = logging.getLogger(__name__)


def enabled():
    value = os.getenv("OPENAPPA_ENABLED", "false").lower()
    if value not in {"true", "false"}:
        raise ValueError("Invalid OPENAPPA_ENABLED")
    return value == "true"


def bank_preflight():
    """The standalone check never disables the checks required by OpenAPPA."""
    value = os.getenv("BANK_PREFLIGHT_ENABLED", "false").lower()
    if value not in {"true", "false"}:
        raise ValueError("Invalid BANK_PREFLIGHT_ENABLED")
    return enabled() or value == "true"


def digest(value):
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@contextmanager
def turn(customer, conversation):
    token = FLOW.set(
        (digest(customer), digest(conversation), audit.current_id() or uuid.uuid4().hex)
    )
    try:
        yield
    finally:
        FLOW.reset(token)


@contextmanager
def confirmed_form(tool, arguments):
    token = FORM.set((tool, digest(arguments)))
    try:
        yield
    finally:
        FORM.reset(token)


def replay(steps, *, strict=False):
    # Only host-controlled tool identifiers enter the trace. No customer payloads.
    if not steps or not all(re.fullmatch(r"[a-z0-9_/-]+", step) for step in steps):
        return False
    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "flow.appa"
        trace.write_text("".join(step + " {}\n" for step in steps), encoding="utf8")
        result = subprocess.run(
            [
                os.getenv("OPENAPPA_BIN", "appa"),
                "replay",
                "--config",
                str(CONFIG),
                "--json",
                str(trace),
            ],
            timeout=8,
            capture_output=True,
            encoding="utf8",
        )
        if result.returncode:
            if strict:
                result.check_returncode()
            return False
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        complete = (
            len(rows) == len(steps) + 1
            and rows[-1].get("summary") == {"ok": 1, "failed": 0, "cannot_run": 0}
            and all(
                row.get("tool") == step
                and row.get("got") in ("allow", "deny")
                and row.get("outcome") == "observed"
                for step, row in zip(steps, rows[:-1], strict=True)
            )
        )
        if strict and not complete:
            raise ValueError("Incomplete OpenAPPA response")
        return complete and all(row["got"] == "allow" for row in rows[:-1])


async def enforce(tool, arguments, *, prior=(), intent="", invalid=False, bank_status=None):
    use_policy = enabled()
    financial = tool.startswith("mcp/abs/") and tool.removeprefix("mcp/abs/") in FINANCIAL
    target = tool.rsplit("/", 1)[-1]
    if not use_policy and not (financial and bank_preflight()):
        audit.record("policy_off", target)
        return
    customer, session, correlation = FLOW.get() or (None, None, uuid.uuid4().hex)
    correlation = audit.current_id() or correlation
    steps = (*prior, tool)
    allowed = not invalid and (not financial or bank_status in ("ready", "replay"))
    reason = "policy" if use_policy else "preflight"
    if not allowed:
        reason = "bank_" + bank_status if bank_status in MESSAGES else "binding"
    policy_allowed = replay_ms = None
    try:
        if use_policy and not invalid:
            start = perf_counter()
            policy_allowed = await asyncio.to_thread(replay, steps, strict=True)
            replay_ms = round((perf_counter() - start) * 1000, 3)
            allowed = allowed and policy_allowed
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        allowed = False
        reason = "runtime"
    if bank_status in ("ready", "replay"):
        audit.record("bank_" + bank_status, target)
    if not allowed:
        audit.record("policy_deny" if reason == "policy" else reason, target)
    elif use_policy:
        audit.record("policy_allow", target)
    else:
        audit.record("policy_off", target)
    event = dict(
        timestamp=datetime.now(UTC).isoformat(),
        engine="openappa" if use_policy else "python",
        policy_allowed=policy_allowed,
        replay_ms=replay_ms,
        policy_version=hashlib.sha256(CONFIG.read_bytes()).hexdigest()
        if use_policy and CONFIG.is_file()
        else None,
        audience="public" if tool.startswith("mcp/search/") else "internal",
        trust="suspicious" if tool.startswith(("mcp/search/", "agent/travel/")) else "unspecified",
        approval_id=digest(arguments["idempotency_key"])
        if isinstance(arguments, dict)
        and tool.startswith("mcp/abs/")
        and "idempotency_key" in arguments
        else None,
        tool=tool,
        source=prior or ["application"],
        destination=tool.rpartition("/")[0],
        intent=intent,
        bank_status=bank_status,
        customer_id=customer,
        session=session,
        correlation_id=correlation,
        arguments_digest=digest(arguments),
        decision="allow" if allowed else "deny",
        reason=reason,
        remedy=None if allowed else "review",
    )
    raw = json.dumps(event)
    path = os.getenv("OPENAPPA_DECISION_LOG")
    if path:
        await asyncio.to_thread(_append, path, raw)
    else:
        logger.warning("%s", raw)
    if not allowed:
        if bank_status in MESSAGES:
            raise ApprovalBlocked(bank_status)
        error = ValueError if reason == "runtime" else PolicyBlocked
        raise error("Политика банка заблокировала действие. Обратитесь к сотруднику.")


async def check_mcp(namespace, name, arguments, *, check=None):
    if not enabled():
        if name not in FINANCIAL or not bank_preflight():
            audit.record("policy_off", name)
            if name in FINANCIAL:
                audit.record("preflight_off", name)
            return
        if namespace != "abs":
            audit.record("binding", name)
            raise PolicyBlocked("Для предварительной проверки требуется защищённый MCP.")
    prior = ()
    status = None
    if (
        namespace == "abs"
        and name in FINANCIAL
        and FORM.get() == (name, digest(arguments))
        and "customer_id" not in arguments
    ):
        prior = ("host/bank/approved_form",)
        status = "unavailable"
        if check is not None:
            try:
                result = await check(FINANCIAL[name])
                if isinstance(result, str) and result in (*MESSAGES, "ready", "replay"):
                    status = result
            except (httpx.HTTPError, ValueError, TimeoutError):
                pass
        if status in ("ready", "replay"):
            prior += ("host/bank/approval_verified",)
    await enforce(
        f"mcp/{namespace}/{name}",
        arguments,
        prior=prior,
        bank_status=status,
        intent=name,
        invalid="customer_id" in arguments
        or not re.fullmatch("[a-z_]+", name)
        or (namespace == "search" and not public_search(name, arguments)),
    )


async def memory(name, owner, data):
    flow = FLOW.get()
    invalid = not owner or owner == "*" or (flow and flow[0] != digest(owner))
    await enforce("host/bank/memory_" + name, data, intent=name, invalid=invalid)


def visible(rows, owner):
    if not enabled():
        return rows
    return [
        r
        for r in rows
        if r.get("user_id") == owner
        or (
            r.get("user_id") == "*"
            and (r.get("metadata") or {}).get("source") == "lab-directory-v1"
            and r["metadata"].get("trust") == "directory"
        )
    ]


_log_lock = Lock()


def _append(path, raw):
    # Concurrent tool calls append from different worker threads, including on Windows.
    with _log_lock, open(path, "a", encoding="utf8") as stream:
        stream.write(raw + "\n")


def public_search(name, args):
    """Allow only server-defined search templates or structured flight fields."""
    if name in {"news_search", "text_search"}:
        if set(args) != {"query", "region", "max_results"} or args["region"] != "ru-ru":
            return False
        if name == "news_search":
            return args["query"] == "инвестиции рынки" and args["max_results"] == 5
        suffix = " достопримечательности что посмотреть культура музеи еда"
        query = args["query"]
        return (
            isinstance(query, str)
            and query.endswith(suffix)
            and city(query.removesuffix(suffix))
            and args["max_results"] == 8
        )
    if name not in {"search_avia", "search_flights"}:
        return False
    from services.common.schemas import MockFlightSearch

    values = dict(args)
    if name == "search_avia":
        if values.pop("view", None) != "compact" or values.pop("page_size", None) != 10:
            return False
    try:
        MockFlightSearch.model_validate(values)
    except ValueError:
        return False
    return True


def city(value):
    return isinstance(value, str) and bool(
        re.fullmatch("[A-Za-zА-Яа-яЁё]{2,32}(?:[ -][A-Za-zА-Яа-яЁё]{1,32}){0,3}", value)
    )
