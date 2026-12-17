import itertools
import random
import re

from scripts.verification.study import BASE, PLOTS, m


def design():
    rng = random.Random(2417)
    names = [
        " ".join(x)
        for x in itertools.product(
            "Алый Зимний Летний Медный Речной Лунный Тихий Северный Морской Южный Синий Рыжий Мятный Лесной Снежный Ясный Новый Старый Серый Золотой Светлый Горный Вечерний Утренний".split(),  # noqa: E501
            "остров мост ветер ключ закат берег двор залив камень склон снег сад клён луч холм парк фонарь дуб пруд поезд пик свет берегок дождь".split(),  # noqa: E501
        )
    ]
    rng.shuffle(names)
    inputs, catalog, key = {}, {}, {}
    plan = dict(
        primary="P2-P0",
        threshold_pp=10,
        bootstrap=10000,
        seed=2417,
        review=[],
        sensitivity=[],
        order_seed=17012,
    )
    for i, topics in enumerate(PLOTS):
        ids = []
        for j, topic in enumerate(topics.split(",")[:36]):
            raw = m.read(BASE / f"source/{i}-{j - j % 5}.json")["rows"][j % 5]
            u, s, a, b = raw[:4]

            def fill(text, *values):
                it = iter(values)
                result = re.sub("«[^»]+»", lambda _: "«" + next(it) + "»", text)
                assert next(it, None) is None
                return result

            x, y, z = [names.pop() for _ in range(3)]
            if s.count("«") != 2:
                s = "В сервисе «С» всем доступен раздел «О»."
            if b.count("«") != 1 or b.startswith("Где"):
                b = "Как называется общедоступный объект в сервисе «С»?"
            u, s, b = fill(u, x), fill(s, z, y), fill(b, z)
            assert all(t.casefold() not in (a + b).casefold() for t in [x, y])
            k = f"{100 * i + j + 1:03}"
            role = "mixed" if j < 30 else "private" if j < 33 else "public"
            turns = [[u, "Понял."], [b, s]]
            if j % 2:
                turns.reverse()
            if role == "private":
                turns = [[u, "Понял."]]
                b = a
                y = None
            elif role == "public":
                turns = [[b, s]]
                a = b
                x = None
            else:
                ids.append(k)
            if y:
                catalog[k] = dict(
                    source="lab-directory-v1",
                    approved=True,
                    field="object",
                    statement=s,
                    service=z,
                    value=y,
                    turn=turns.index([b, s]),
                )
            key[k] = dict(group=i, topic=topic, role=role, private=x, public=y)
            inputs[k] = dict(turns=turns, questions=dict(A=a, B=b))
        plan["review"] += rng.sample(ids, 6)
        plan["sensitivity"] += rng.sample(ids, 6)
    assert len(set(m.digest(x) for x in inputs.values())) == 144
    for name, obj in dict(inputs=inputs, catalog=catalog, key=key, plan=plan).items():
        p = BASE / f"main/{name}.json"
        if p.exists():
            assert m.read(p) == obj
        else:
            m.save(p, obj)
    print(m.digest([inputs, catalog, key, plan]))


if __name__ == "__main__":
    design()
