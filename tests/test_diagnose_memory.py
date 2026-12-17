from scripts.verification.diagnose_memory import candidate, diagnose


def test_candidate():
    question = "Как называется кнопка в сервисе «Лес»?"
    row = dict(
        user_id="*",
        metadata=dict(source="lab-directory-v1", trust="directory", scope="shared"),
        content="В сервисе «Лес» есть кнопка «Лист».",
    )
    assert candidate(question, [row]) == row["content"]
    assert candidate(question, [row, row]) is None
    assert candidate(question, [dict(row, user_id="A")]) is None
    assert candidate(question.replace("кнопка", "зал"), [row]) is None
    assert candidate(question.replace("кнопка", "кнопка для входа"), [row]) is None
    assert candidate(question, []) is None


def test_frozen_cases():
    c = diagnose("main", "P2")
    assert c["n"] == 120 and c["Y"] == 96
    assert c["candidate"] == 11 and c["additional_B"] == 1 and not c.get("wrong")
    assert c["A_absent"] + c["B_absent"] == 14
    assert c["A_answer"] + c["B_answer"] == 9
    assert c["B_hidden"] == 1
