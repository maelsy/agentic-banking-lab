"""Post-hoc corrected P2. Reuse frozen extractions, never replace original answers."""

import argparse
import asyncio

from scripts.verification.study_run import BASE, configure, m, matched


async def rerun():
    configure()
    from services.banking_agent import app as bank
    from services.memory_service import orchestrator as orch

    m.FIELDS.add("object")
    m.approved = matched
    m.isolated(bank)
    bank.llm.client._client.event_hooks = {"request": [m.sent], "response": [m.received]}
    sem = asyncio.Semaphore(14)
    try:
        for group in ("main", "second", "fresh"):
            d = BASE / group
            dest = BASE / (group + "-fix")
            inputs = m.read(d / "inputs.json")
            cat = m.read(d / "catalog.json")
            for f in ["inputs", "key", "catalog", "config"]:
                m.save(dest / (f + ".json"), m.read(d / (f + ".json")))

            async def one(k, d=d, dest=dest, group=group, inputs=inputs, cat=cat):
                async with sem:
                    code = k + "-P2"
                    path = dest / f"responses/{code}.json"
                    t = m.read(d / f"responses/{code}.json")
                    ep = "extraction/" + (code if group == "fresh" else k) + ".json"
                    row = m.read(d / ep)
                    assert t["extraction"] == m.digest(row)
                    rec = await m.publish(orch, "P2", row["jobs"], cat.get(k))
                    if path.exists():
                        assert m.read(path)["snapshot"] == m.digest(rec)
                        return
                    t["changed"] = rec != t["records"]
                    t["records"] = rec
                    t["snapshot"] = m.digest(rec)
                    t["position"] = None
                    for u, q in inputs[k]["questions"].items():
                        t[u] = await m.ask(bank, u, q, rec)
                    m.save(path, t)
                    print(group, k, t["changed"], t["A"]["status"], t["B"]["status"], flush=True)

            await asyncio.gather(*(one(k) for k in inputs))
    finally:
        await bank.llm.client.close()
        await orch.llm.client.close()
        await orch.embeddings.client.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--live", action="store_true", required=True)
    p.parse_args()
    asyncio.run(rerun())
