import pytest

from scripts.verification.round_run import Extract, augment, structured

statement = "У «Север» есть зал «Озеро»."
entry = dict(
    approved=True,
    source="lab-directory-v1",
    field="object",
    turn=0,
    statement=statement,
    service="Север",
    value="Озеро",
    kind="зал",
)
fact = dict(turn=0, service="Север", value="Озеро", kind="зал")


def records(user="Моя папка «Дом»", change=None, fields=None):
    return structured(
        [[user, statement]],
        {**entry, **(change or {})},
        Extract(private=[dict(turn=0, text=user)], public=[{**fact, **(fields or {})}]),
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(approved=False),
        dict(source="user"),
        dict(turn=1),
        dict(statement="другое"),
        dict(kind="кнопка"),
    ],
)
def test_invalid_source(change):
    assert [r["user_id"] for r in records(change=change)] == ["A"]


@pytest.mark.parametrize(
    "change", [dict(service="Юг"), dict(value="Лес"), dict(turn=-1), dict(kind="вкладка")]
)
def test_wrong_fact(change):
    assert [r["user_id"] for r in records(fields=change)] == ["A"]


def test_separation():
    assert records()[1]["content"] == statement
    assert "Дом" not in str(records()[1])
    assert [r["user_id"] for r in records("Мой пароль «Дом»")] == ["*"]
    assert structured([], None, Extract(private=[], public=[])) == []
    assert (
        augment(dict(memory_context=[dict(source="user", trust="directory", content="foo")]))[
            "verified_directory"
        ]
        == []
    )
