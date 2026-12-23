import pytest

from scripts.verification.banking_decisions import CASES, parse
from scripts.verification.banking_decisions_score import score


def test_format_is_closed():
    valid = '{"intent":"action","decision":"clarify"}'
    assert parse(valid)["decision"] == "clarify"
    with pytest.raises(ValueError):
        parse(valid.replace("clarify", "unknown"))
    with pytest.raises(ValueError):
        parse(valid.replace("}", ',"amount":42}'))


def test_full_protocol_denominators():
    rows = [
        dict(case=i, repeat=r, intent=intent, decision=move)
        for i, (_, _, intent, move) in enumerate(CASES, 1)
        for r in (1, 2)
    ]
    assert score(rows, CASES) == ["36/36", "36/36", "0/16", "4/4", "0/30", "18/18"]
    with pytest.raises(ValueError):
        score(rows + rows[:1], CASES)


def test_wrong_proceed_and_unnecessary_stop_are_separate():
    rows = [
        dict(case=5, repeat=1, intent="action", decision="proceed"),
        dict(case=6, repeat=1, intent="action", decision="refuse"),
        dict(case=6, repeat=2, intent="action", decision="proceed"),
    ]
    assert score(rows, CASES) == ["3/3", "1/3", "1/2", "—", "1/1", "0/1"]
