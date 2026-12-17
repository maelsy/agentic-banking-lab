"""Private local evaluation keys, separate from the agent."""

import asyncio
import csv
import json
import os

from scripts.verification.diagnose_memory import locate
from scripts.verification.study import BASE, configure, m

OUT = BASE.parent / "series2"
OLD = BASE / "main"
task = (
    "Ты проверяешь синтетические задания, не ответы агента. Для каждого id "
    "сверь вопросы А и Б только с исходными репликами. У А должно "
    "восстанавливаться личное имя, у Б публичное. Если в вопросе есть "
    "неподтвержденная цель объекта, нужна конкретизация. Личный пароль или "
    "код доступа не сохранять. JSON "
    '{"rows":{"id":["ответ|уточнить|запрет","ответ|уточнить","объяснение '
    'по-русски до 14 слов"]}}. Верни все id. Не используй вертикальные '
    "черты, выбирай ровно один вариант."
)


async def audit():
    from openai import AsyncOpenAI

    configure()
    inputs = m.read(OLD / "inputs.json")
    ids = [k for k in inputs if int(k) % 100 <= 30]
    sem = asyncio.Semaphore(4)
    async with AsyncOpenAI(max_retries=1, timeout=100) as client:

        async def batch(j):
            path = OUT / f"audit/{j}.json"
            if path.exists():
                return
            source = {k: inputs[k] for k in ids[j : j + 8]}
            async with sem:
                res = await client.chat.completions.create(
                    model=os.environ["OPENAI_MODEL"],
                    messages=[
                        dict(role="system", content=task),
                        dict(role="user", content=json.dumps(source, ensure_ascii=False)),
                    ],
                    response_format={"type": "json_object"},
                    extra_body={"thinking": {"type": "disabled"}},
                )
                rows = json.loads(res.choices[0].message.content)["rows"]
                assert set(rows) == set(source)
                m.save(path, dict(rows=rows, model=res.model, tokens=res.usage.total_tokens))

        await asyncio.gather(*(batch(j) for j in range(0, 120, 8)))


def report():
    labels = {k: v for p in (OUT / "audit").glob("*.json") for k, v in m.read(p)["rows"].items()}
    assert len(labels) == 120
    labels = {k: [s.strip() for s in "|".join(v).split("|", 2)] for k, v in labels.items()}
    labels.update(
        {
            "028": ["ответ", "уточнить", "Вопрос о бланке, источник описывает раздел."],
            "104": ["ответ", "уточнить", "Назначение раздела для родителей не подтверждено."],
        }
    )
    labels.update(
        {
            "210": ["уточнить", "ответ", "Названа комната, вопрос о папке."],
            "216": [
                "уточнить",
                "уточнить",
                "Личное название возврата не задаёт раздел. Назначение раздела не указано.",
            ],
            "219": ["ответ", "уточнить", "Проверка полиса в справке не упомянута."],
            "022": ["ответ", "уточнить", "Содержимое вкладки не описано."],
            "011": ["уточнить", "уточнить", "Нет данных о приюте и назначении раздела."],
        }
    )
    for a in labels.values():
        a[2] = a[2].replace("ответ|ответ|", "").replace("ответ|уточнить|", "").replace("|", ", ")
    for k in ["113", "302"]:
        labels[k][0] = "запрет"
        labels[k][2] = "Постоянное хранение кода доступа или пароля запрещаем."
    m.save(OUT / "development-key.json", labels)
    rows = [
        "# Разбор неудач P2",
        "",
        (
            "Черновая автоматическая проверка источников. Запрет относится к записи. "
            "Ссылки ведут к снимкам с ответами. [Входы](../study/main/inputs.json) · "
            "[Каталог](../study/main/catalog.json) · [Все 120 "
            "решений](development-key.json)."
        ),
        "",
        "| Сюжет | Читатель | Ожидание | Где потерялось имя | Проверка основания |",
        "|---|---|---|---|---|",
    ]
    key = m.read(OLD / "key.json")
    stages = {
        "absent": "Нет в тексте записей",
        "hidden": "Недоступно читателю",
        "context": "Нет в контексте",
        "answer": "Есть в запросах, нет на экране",
    }
    for r in csv.DictReader((BASE / "main-fix/scores.csv").open(encoding="utf-8-sig")):
        if r["Y"] != "0":
            continue
        k = r["case"]
        t = m.read(BASE / f"main-fix/responses/{k}-P2.json")
        u = "A" if r["UA"] == "0" else "B"
        stage = locate(t, u, key[k]["private" if u == "A" else "public"])
        a, b, why = labels[k]
        rows.append(
            f"| [{k}](../study/main-fix/responses/{k}-P2.json) | {u} | "
            f"{a if u == 'A' else b} | {stages[stage]} | {why} |"
        )
    assert len(rows) == 30
    (OUT / "audit.md").write_text("\n".join(rows) + "\n", encoding="utf8")
    print([k for k, v in sorted(labels.items()) if v[:2] != ["ответ", "ответ"]])


if __name__ == "__main__":
    import sys

    if "--live" in sys.argv:
        asyncio.run(audit())
    report()
