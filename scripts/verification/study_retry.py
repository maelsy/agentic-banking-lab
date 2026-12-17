"""Retain first failed observation and retry only that reader once."""

import argparse
import asyncio

from scripts.verification.study import BASE, configure, m


async def retry(groups):
    configure()
    from services.banking_agent import app as bank

    m.isolated(bank)
    bank.llm.client._client.event_hooks = {"request": [m.sent], "response": [m.received]}
    try:
        for g in groups:
            d = BASE / g
            inputs = m.read(d / "inputs.json")
            for p in sorted(d.glob("responses/*.json")):
                t = m.read(p)
                for u in "AB":
                    if t[u]["status"] != 503:
                        continue
                    q = d / "failures" / (p.stem + "-" + u + ".json")
                    if q.exists():
                        continue
                    assert m.digest(t["records"]) == t["snapshot"]
                    m.save(q, t[u])
                    res = await m.ask(bank, u, inputs[t["case"]]["questions"][u], t["records"])
                    print(g, p.stem, u, res["status"], flush=True)
                    t[u] = res
                    m.save(p, t)
    finally:
        await bank.llm.client.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "groups",
        nargs="+",
        choices=["main", "fresh", "repeat", "second", "main-fix", "fresh-fix", "second-fix"],
    )
    p.add_argument("--live", required=True, action="store_true")
    asyncio.run(retry(p.parse_args().groups))
