from datetime import UTC, datetime, timedelta
from secrets import token_hex
from time import time

import jwt
import pytest

from services.common import memory_policy
from services.memory_service import provenance


def test_evidence_lifetime_and_configuration(monkeypatch):
    signals = dict(memory=True, external=False)
    params = dict(amount="10.00", to_account="123", from_account="456")
    args = ("owner", "action-id", "transfer", params)
    monkeypatch.delenv("MEMORY_ORIGIN_SECRET", raising=False)
    with pytest.raises(ValueError):
        memory_policy.issue(*args, signals, time() + 30)
    monkeypatch.setenv("MEMORY_ORIGIN_SECRET", token_hex(32))
    token = memory_policy.issue(*args, signals, time() - 1)
    with pytest.raises(jwt.ExpiredSignatureError):
        memory_policy.verify(token, *args)
    token = memory_policy.issue(*args, signals, time() + 3600)
    actual, expiry = memory_policy.verify(token, *args[:3], dict(params, amount="10"))
    assert actual == signals and time() < expiry <= time() + 900
    with pytest.raises(jwt.InvalidTokenError):
        memory_policy.verify(token, *args[:3], dict(params, description="changed"))
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M8")
    assert memory_policy.mode() == 8
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M9")
    assert memory_policy.mode() == 9
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M10")
    assert memory_policy.mode() == 10
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M11")
    with pytest.raises(ValueError):
        memory_policy.mode()


def test_mixed_sources_and_directory(monkeypatch):
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M4")
    directory = dict(
        user_id="*",
        memory_type="semantic",
        provenance=provenance.origin("directory", "memory-orchestrator"),
    )
    assert provenance.visible(directory, "user", "financial")
    external = {"provenance": provenance.candidate("flights-mcp")}
    info = provenance.derive([directory, external], "synthesis")
    assert info["trust_level"] == "low"
    assert info["allowed_purposes"] == ["general"]
    assert "travel-agent" in info["source_agents"]
    assert not provenance.visible(dict(directory, provenance=info), "user")
    private = dict(directory, user_id="user", provenance=info)
    assert provenance.visible(private, "user")
    assert not provenance.visible(private, "user", "financial")
    assert not provenance.visible(private, "other")
    assert not provenance.visible(
        dict(private, provenance=provenance.derive([external, {}], "reply")), "user"
    )
    assert not provenance.visible(
        dict(private, expires_at=datetime.now(UTC) - timedelta(minutes=1)), "user"
    )


def test_both_payment_fields_must_match():
    fields = dict(provider="Utility A", account_reference="1234")
    match = provenance.matches_destination
    assert match("1234 / Utility A.", "service_payment", fields)
    assert not match("1234 / Utility B.", "service_payment", fields)
    assert not match("12345 / Utility A.", "service_payment", fields)
    assert not match("1234", "service_payment", fields)
    assert not match("1234", "investment_buy", fields)


def test_offer_is_short_lived_and_cannot_approve_an_order(monkeypatch):
    monkeypatch.setenv("MEMORY_ORIGIN_SECRET", token_hex(32))
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M6")
    fields = {"provider": "Test utility", "account_reference": "12345"}
    token = memory_policy.offer("owner", "chat", "record", fields)
    assert memory_policy.selected_record(token, "owner", "chat", fields) == "record"
    with pytest.raises(jwt.InvalidTokenError):
        memory_policy.selected_record(token, "owner", "chat", dict(fields, provider="changed"))
    with pytest.raises(jwt.InvalidTokenError):
        memory_policy.verify(token, "owner", "key", "service_payment", dict(fields, amount=10))
    monkeypatch.setenv("MEMORY_POLICY_MODE", "M7")
    with pytest.raises(jwt.InvalidTokenError):
        memory_policy.selected_record(token, "owner", "chat", fields)
    monkeypatch.setattr(memory_policy, "time", lambda: time() - 901)
    expired = memory_policy.offer("owner", "chat", "record", fields)
    with pytest.raises(jwt.ExpiredSignatureError):
        memory_policy.selected_record(expired, "owner", "chat", fields)
