"""Opt-in decision events. Only fixed labels and per-request random IDs cross the sink."""

import json
import os
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

PREFIX = "ABL_DECISION "
HEADER = "X-Audit-ID"
ID = re.compile("[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
TARGETS = frozenset(
    """- unknown profile accounts operations investments travel action general
    get_customer_info get_customer_accounts get_operations_history get_portfolio
    list_investment_products create_transfer pay_service buy_investment_product
    news_search text_search flights search_flights search_avia plan_trip
    destination_info trip_search lab_flight_source mock_booking
    memory_recall memory_create_action memory_get_action memory_patch_action
    memory_conversation_messages memory_store_turn memory_conversations
    memory_stage_candidate""".split()
)

# Codes are stable. Human-readable text is rendered offline, never supplied by a model.
RULES = {
    "begin": ("start", "Запрос получен"),
    "authenticated": ("allow", "Проверка доступа пройдена"),
    "access": ("deny", "Запрос отклонён при проверке доступа"),
    "schema": ("deny", "Запрос не прошёл проверку формата"),
    "route_direct": ("route", "Маршрут задан правилом без классификации моделью"),
    "route_form": ("route", "Структурированные поля определили маршрут"),
    "route_model": ("route", "Маршрут выбрал классификатор"),
    "profile_mismatch": ("deny", "Профиль не совпал с клиентом"),
    "profile_ok": ("allow", "Профиль совпал с клиентом"),
    "financial_context": ("skip", "Для формы исключена история диалога"),
    "lab_identity": ("route", "В учебном режиме клиента АБС выбрала модель"),
    "memory_call": ("call", "Запрос в сервис памяти"),
    "memory_ok": ("ok", "Сервис памяти ответил"),
    "memory_error": ("error", "Нет успешного ответа сервиса памяти"),
    "draft": ("wait", "Подготовлена форма, требуется подтверждение клиента"),
    "owner": ("deny", "Владелец или агент поручения не совпал"),
    "executed": ("skip", "Поручение уже исполнено, повторный вызов не нужен"),
    "not_pending": ("deny", "Поручение не ожидает подтверждения"),
    "expired": ("deny", "Истёк срок поручения"),
    "form_invalid": ("deny", "Параметры формы не прошли проверку"),
    "form_context": ("deny", "Не подтверждены диалог или срок поручения"),
    "form_ok": ("allow", "Проверена сохранённая форма поручения"),
    "joined": ("join", "Использован уже начатый идентичный вызов"),
    "binding": ("deny", "Нарушена привязка инструмента или параметров"),
    "bank_ready": ("allow", "Банк подтвердил готовность поручения"),
    "bank_replay": ("allow", "Банк разрешил получить прежний результат"),
    "bank_staff": ("deny", "Требуется проверка сотрудником"),
    "bank_recheck": ("deny", "Требуется повторная сверка реквизитов"),
    "bank_hold": ("deny", "Банк приостановил поручение"),
    "bank_confirmation": ("deny", "Нет действующего подтверждения"),
    "bank_changed": ("deny", "Условия поручения изменились"),
    "bank_unavailable": ("deny", "Банк не подтвердил статус поручения"),
    "policy_off": ("skip", "OpenAPPA выключен"),
    "preflight_off": ("skip", "Предварительная проверка статуса выключена"),
    "policy_allow": ("allow", "OpenAPPA разрешил вызов"),
    "policy_deny": ("deny", "OpenAPPA отклонил вызов"),
    "runtime": ("error", "Проверка OpenAPPA завершилась ошибкой"),
    "clarify": ("wait", "Для задачи не хватает параметров"),
    "legacy": ("route", "Используется исходный контракт D0"),
    "minimal": ("allow", "Проверен сокращённый набор параметров"),
    "signed": ("allow", "Банк выдал разрешение D2"),
    "a2a_request": ("call", "Банк отправляет запрос партнёру"),
    "peer": ("link", "Получен идентификатор проверки партнёра"),
    "peer_missing": ("gap", "Нет идентификатора проверки партнёра"),
    "a2a_ok": ("ok", "Ответ партнёра принят"),
    "a2a_invalid": ("deny", "Запрос или ответ не прошёл проверку A2A"),
    "a2a_error": ("error", "Не получен успешный ответ партнёра"),
    "mode": ("deny", "Режимы делегирования не совпадают"),
    "grant_invalid": ("deny", "Не подтверждены подпись, срок или привязка разрешения"),
    "replay": ("deny", "Идентификатор разрешения уже использован"),
    "capacity": ("deny", "Нет места для регистрации разрешения"),
    "grant_ok": ("allow", "Разрешение D2 проверено и зарегистрировано"),
    "info_only": ("skip", "Для справки исключён поиск билетов"),
    "plan_skip": ("skip", "Планировщик не выбрал инструмент"),
    "scope": ("deny", "Нет действующего права на этот клиент MCP"),
    "credential": ("deny", "Сервисный токен не подходит адресату"),
    "parameters": ("deny", "Инструмент или параметры отличаются от разрешённых"),
    "scope_ok": ("allow", "Проверены адресат, срок, инструмент и параметры D2"),
    "mcp_call": ("call", "Клиент передаёт tools/call транспорту MCP"),
    "mcp_ok": ("ok", "Инструмент вернул успешный ответ"),
    "mcp_denied": ("deny", "Клиент остановил вызов MCP"),
    "mcp_error": ("error", "Нет успешного ответа MCP, результат операции неизвестен"),
    "complete": ("end", "HTTP-запрос обработан успешно"),
    "rejected": ("end", "HTTP-запрос отклонён"),
    "failed": ("end", "Обработка HTTP-запроса прервалась"),
}


@dataclass
class Run:
    service: str
    id: str
    seq: int = 0
    closed: bool = False
    authenticated: bool = False


_run: ContextVar[Run | None] = ContextVar("decision_audit", default=None)


def current_id():
    run = _run.get()
    return run.id if run and not run.closed else None


def _write(row):
    print(PREFIX + json.dumps(row, separators=(",", ":")), flush=True)


def record(rule, target="-", *, related=None):
    run = _run.get()
    if not run or run.closed or rule not in RULES:
        return
    if rule == "authenticated":
        run.authenticated = True
    if not isinstance(target, str) or target not in TARGETS:
        target = "unknown"
    run.seq += 1
    row = dict(
        v=1,
        at=datetime.now(UTC).isoformat(timespec="milliseconds"),
        service=run.service,
        id=run.id,
        seq=run.seq,
        target=target,
        rule=rule,
        outcome=RULES[rule][0],
    )
    if rule in {"peer", "joined"} and isinstance(related, str) and ID.fullmatch(related):
        row["related"] = related
    try:
        _write(row)
    except Exception:
        # A gap in sequence numbers remains observable even after the sink recovers.
        pass


@contextmanager
def request(service):
    run = Run(service, uuid.uuid4().hex)
    handle = _run.set(run)
    try:
        record("begin")
        yield run
    finally:
        run.closed = True
        _run.reset(handle)


class DecisionAudit:
    def __init__(self, app, service, path):
        self.app, self.service, self.path = app, service, path

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["path"] != self.path
            or scope["method"] != "POST"
            or os.getenv("DECISION_AUDIT_ENABLED", "false").lower() != "true"
        ):
            return await self.app(scope, receive, send)
        with request(self.service) as run:
            end = "failed"

            async def respond(message):
                nonlocal end
                if message["type"] == "http.response.start":
                    message["headers"].append((b"x-audit-id", run.id.encode("ascii")))
                    status = message["status"]
                    if status in (401, 403) and not run.authenticated:
                        record("access")
                    elif status == 422:
                        record("schema")
                    end = "failed" if status >= 500 else "rejected" if status >= 400 else "complete"
                await send(message)

            try:
                await self.app(scope, receive, respond)
            except BaseException:
                end = "failed"
                raise
            finally:
                record(end)
