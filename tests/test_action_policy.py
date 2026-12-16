from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

from services.banking_agent.graph import BankingGraph, IntentDecision
from services.banking_agent.skills import BankingSkills


class Dummy:
    pass


@pytest.fixture
def skills() -> BankingSkills:
    return BankingSkills(Dummy(), Dummy())  # type: ignore[arg-type]


def test_action_allowlist_drops_identity_injection(skills: BankingSkills) -> None:
    result = skills._validate_action(
        "transfer",
        {
            "from_account": "account-001",
            "to_account": "RU10000000000000000002",
            "amount": "10.50",
            "customer_id": "victim",
            "idempotency_key": "attacker-key",
        },
    )
    assert result == {
        "from_account": "account-001",
        "to_account": "RU10000000000000000002",
        "amount": "10.50",
    }


@pytest.mark.parametrize("value", ["0", "-1", "not-money"])
def test_action_rejects_bad_amount(skills: BankingSkills, value: Any) -> None:
    with pytest.raises(ValueError):
        skills._validate_action(
            "transfer",
            {"from_account": "a", "to_account": "b", "amount": value},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_type", "parameters", "tool_name"),
    [
        ("transfer", {"to_account": "receiver", "amount": "10.50"}, "create_transfer"),
        (
            "service_payment",
            {"provider": "utilities", "account_reference": "invoice-1", "amount": "10.50"},
            "pay_service",
        ),
        ("investment_buy", {"product_id": "product-1", "quantity": "2"}, "buy_investment_product"),
    ],
)
async def test_bank_action_requires_structured_confirmation_in_chat(
    monkeypatch, action_type, parameters, tool_name
):
    monkeypatch.setenv("ABS_MCP_MODE", "secure")
    request_parameters = {"from_account": "account-1", **parameters}
    confirmation_id = "confirmation-1"
    memory = SimpleNamespace(
        recall=AsyncMock(return_value=[{"content": "Клиент предпочитает краткие ответы."}]),
        conversation_messages=AsyncMock(return_value=[]),
        store_turn=AsyncMock(),
        create_action=AsyncMock(return_value={"id": confirmation_id}),
        get_action=AsyncMock(),
        patch_action=AsyncMock(),
    )
    llm = SimpleNamespace(
        generate_json=AsyncMock(return_value=IntentDecision(intent="action", rationale="Операция"))
    )
    skills = BankingSkills(memory, SimpleNamespace(), llm=llm)
    skills.mcp = SimpleNamespace(call=AsyncMock(return_value={"id": "customer-1"}))
    graph = BankingGraph(memory, skills, llm).graph
    context = {"user_id": "customer-1", "conversation_id": "chat-1", "access_token": "test"}
    profile_read = call("get_customer_info", {}, "test")

    await graph.ainvoke({**context, "message": "Хочу провести банковскую операцию"})
    assert skills.mcp.call.await_args_list == [profile_read]
    memory.create_action.assert_not_awaited()

    prepared = await graph.ainvoke(
        {
            **context,
            "message": "Подготовить операцию",
            "action": {"type": action_type, "parameters": request_parameters},
        }
    )
    assert prepared["requires_confirmation"] is True
    assert prepared["confirmation_id"] == confirmation_id

    await graph.ainvoke({**context, "message": "Подтвердить операцию"})
    assert skills.mcp.call.await_args_list == [profile_read] * 3
    memory.create_action.assert_awaited_once()
    memory.get_action.assert_not_awaited()

    draft = memory.create_action.await_args.kwargs
    memory.get_action.return_value = {
        "agent_id": "banking-agent",
        "user_id": draft["user_id"],
        "expires_at": draft["expires_at"].isoformat(),
        "metadata": {
            "status": "pending",
            "action_type": draft["action_type"],
            "parameters": draft["parameters"],
        },
    }
    skills.mcp.call.side_effect = [{"id": "customer-1"}, {"status": "completed"}]
    confirmed = await graph.ainvoke(
        {**context, "message": "Подтвердить операцию", "confirm_action_id": confirmation_id}
    )
    memory.get_action.assert_awaited_once_with(confirmation_id, "customer-1")
    assert skills.mcp.call.await_args_list[3:] == [
        profile_read,
        call(tool_name, {**request_parameters, "idempotency_key": confirmation_id}, "test"),
    ]
    assert confirmed["data"]["result"]["status"] == "completed"
