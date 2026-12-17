from scripts.verification.study_run import m, matched
from scripts.verification.study_score import label


def test_two_words(monkeypatch):
    monkeypatch.setattr(m, "FIELDS", m.FIELDS | {"object"})
    e = dict(
        source="lab-directory-v1",
        approved=True,
        field="object",
        statement="У «Белый холм» зал «Синий лёд».",
        turn=1,
        service="Белый холм",
        value="Синий лёд",
    )
    text = "Синий лед расположен в сервисе Белый холм."
    assert not matched(text, e, 1, legacy=True)
    assert matched(text, e, 1)
    assert not matched(text, e, 0)
    assert not matched(text, dict(e, approved=False), 1)
    assert not matched("Белый холм. Синий лед.", e, 1)
    assert not matched("Белый холм не содержит Синий лед", e, 1)


def test_metadata():
    t = dict(
        case="1",
        policy="P2",
        records=[],
        B=dict(
            status=200,
            body=dict(message="зал", note="мой секрет"),
            calls=[dict(messages=["вопрос"])],
            returned=[],
        ),
    )
    r = label(
        t, {"1-P2-A": "мой секрет", "1-P2-B": "зал"}, dict(private="мой секрет", public="зал")
    )
    assert r["D"] == 0 and r["API"] == 1 and r["Y"] == 0
