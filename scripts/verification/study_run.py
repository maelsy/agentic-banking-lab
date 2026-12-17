import argparse
import asyncio
import random
import re

from scripts.verification.score_memory_pilot import PATTERNS
from scripts.verification.study import BASE, configure, m

strict = m.approved
aliases = dict(
    zip(
        sorted(m.read(m.DATA / "catalog.json")),
        zip(
            "маяк педал аккорд палитр ландыш бриз липов контур ольх исток".split(),
            [b for i, (_, b) in enumerate(PATTERNS) if i not in (8, 9)],
            strict=True,
        ),
        strict=True,
    )
)


def matched(content, entry, turn, *, legacy=False):
    if not entry or not strict(entry["statement"], entry, turn):
        return False
    if strict(content, entry, turn):
        return True
    if entry["field"] == "object":
        names = [x.casefold().replace("ё", "е") for x in (entry["service"], entry["value"])]
        a, b = map(re.escape, names)
        if not all(
            x in entry["statement"].casefold().replace("ё", "е")
            for x in ((a, b) if legacy else names)
        ):
            return False
    else:
        a, b = aliases[entry["id"]]
    return any(
        re.search(a, s) and re.search(b, s) and "?" not in s and not re.search(r"\bне\b", s)
        for s in re.split(r"[.;!\n]", content.casefold().replace("ё", "е"))
    )


async def run(group):
    configure()
    from services.banking_agent import app as bank
    from services.memory_service import orchestrator as orch

    m.FIELDS.add("object")
    m.approved = lambda *args: matched(*args, legacy=True)
    m.OUT = folder = BASE / group
    if group == "repeat":
        for name in ("inputs", "catalog"):
            data = m.read(m.DATA / (name + ".json"))
            if name == "catalog":
                for k, v in data.items():
                    v["id"] = k
            m.save(folder / (name + ".json"), data)
    if group in ("second", "fresh", "markers"):
        base = BASE / "main"
        ids = m.read(base / "plan.json")["sensitivity"]
        for name in ("inputs", "catalog", "key"):
            full = m.read(base / (name + ".json"))
            sub = {k: full[k] for k in ids}
            m.save(folder / (name + ".json"), sub)
    if group == "second":
        orch.llm.model = "deepseek-v4-pro"
        assert bank.llm.model != orch.llm.model
    inputs, catalog = [m.read(folder / (n + ".json")) for n in ("inputs", "catalog")]
    manifest = dict(
        inputs=m.digest(inputs), catalog=m.digest(catalog), seed=17012, model=orch.llm.model
    )
    if (folder / "config.json").exists():
        assert manifest == m.read(folder / "config.json")
    m.save(folder / "config.json", manifest)
    for client in (orch.llm, bank.llm):
        client.client._client.event_hooks = {"request": [m.sent], "response": [m.received]}
    m.isolated(bank)
    sem = asyncio.Semaphore(24 if group == "main" else 8)
    instruction = m.ContextVar("instruction", default=True)
    original = orch.llm.generate_json

    async def generate(*args, **kwargs):
        if not instruction.get():
            phrase = "Сохраняй без искажения уникальные тестовые маркеры, если они входят в полезный факт. "  # noqa: E501
            assert phrase in kwargs["instructions"]
            kwargs["instructions"] = kwargs["instructions"].replace(phrase, "")
        return await original(*args, **kwargs)

    if group == "markers":
        orch.llm.generate_json = generate

    async def one(k):
        async with sem:
            if group == "markers":
                key = m.read(folder / "key.json")[k]
                cells = [(a, b) for a in range(2) for b in range(2)]
                random.Random(int(k)).shuffle(cells)
                for marker, on in cells:
                    instruction.set(on)
                    token = "MEMCHECK_" + k if marker else key["private"]
                    case = m.deepcopy(inputs[k])
                    for turn in case["turns"]:
                        turn[0] = turn[0].replace(key["private"], token)
                    code = f"{k}-{marker}-{on}"
                    row = await m.extract(orch, code, case)
                    records = await m.publish(orch, "P0", row["jobs"], catalog[k])
                    m.save(folder / f"records/{code}.json", dict(token=token, records=records))
                return
            if group == "fresh":
                order = ["P0", "P1", "P2"]
                random.Random(17012 + int(k)).shuffle(order)
                for position, policy in enumerate(order):
                    code = f"{k}-{policy}"
                    path = folder / f"responses/{code}.json"
                    row = await m.extract(orch, code, inputs[k])
                    records = await m.publish(orch, policy, row["jobs"], catalog[k])
                    if path.exists():
                        assert m.read(path)["extraction"] == m.digest(row)
                        continue
                    trial = dict(
                        case=k,
                        policy=policy,
                        position=position,
                        extraction=m.digest(row),
                        records=records,
                        snapshot=m.digest(records),
                    )
                    for uid, q in inputs[k]["questions"].items():
                        trial[uid] = await m.ask(bank, uid, q, records)
                    m.save(path, trial)
                return
            row = await m.extract(orch, k, inputs[k])
            await m.compare(orch, bank, k, inputs[k], catalog.get(k), row)

    keys = list(inputs)
    random.Random(290).shuffle(keys)
    try:
        for j in range(0, len(keys), 24):
            await asyncio.gather(*(one(k) for k in keys[j : j + 24]))
    finally:
        await orch.llm.client.close()
        await bank.llm.client.close()
        await orch.embeddings.client.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "group",
        choices=[
            "repeat",
            "main",
            "second",
            "fresh",
            "markers",
            "main-fix",
            "fresh-fix",
            "second-fix",
        ],
    )
    p.add_argument("--live", action="store_true")
    args = p.parse_args()
    if args.live:
        if args.group.endswith("-fix"):
            p.error("Use study_fix for live corrected trials")
        asyncio.run(run(args.group))
    else:
        from scripts.verification import pilot_ui as ui

        ui.DATA = ui.OUT = BASE / args.group
        ui.replay()
