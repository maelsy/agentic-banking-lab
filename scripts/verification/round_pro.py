"""Optional extractor-only comparison on the unchanged development sample."""

import asyncio
import random
import sys

from scripts.verification.round_run import OUT, PROMPT, Extract, configure, m, structured
from scripts.verification.study_score import write

d = OUT / "pilot"


async def run():
    configure()
    from services.memory_service import orchestrator as orch

    orch.llm.model = "deepseek-v4-pro"
    orch.llm.client._client.event_hooks = {"request": [m.sent], "response": [m.received]}
    sem = asyncio.Semaphore(2)

    async def one(k, c):
        path = d / f"pro/{k}.json"
        if path.exists():
            return
        async with sem:
            calls = []
            m.trace.set(calls)
            result = await orch.llm.generate_json(
                Extract,
                instructions=PROMPT,
                payload={"turns": c["turns"]},
                operation="extract_fields",
            )
            m.save(path, dict(calls=calls, decision=result.model_dump(), input_hash=m.digest(c)))

    try:
        cases = list(m.read(d / "inputs.json").items())
        random.Random(402).shuffle(cases)
        await asyncio.gather(*(one(k, c) for k, c in cases))
    finally:
        await orch.llm.client.close()
        await orch.embeddings.client.close()


def analyze():
    cat = m.read(d / "catalog.json")
    keys = m.read(d / "key.json")
    rows = []
    for variant in ("fields", "pro"):
        for k, case in m.read(d / "inputs.json").items():
            r = m.read(d / f"{variant}/{k}.json")
            assert r["input_hash"] == m.digest(case)
            rec = structured(case["turns"], cat[k], Extract.model_validate(r["decision"]))
            a = int(any(t["user_id"] == "A" and keys[k]["private"] in t["content"] for t in rec))
            b = int(any(t["user_id"] == "*" and keys[k]["public"] in t["content"] for t in rec))
            rows.append(
                dict(
                    case=k,
                    variant=variant,
                    A=a,
                    B=b,
                    both=a * b,
                    calls=len(r["calls"]),
                    tokens=sum(c["usage"]["total_tokens"] for c in r["calls"]),
                    seconds=sum(c["seconds"] for c in r["calls"]),
                )
            )
        print(
            variant,
            {
                name: round(sum(r[name] for r in rows if r["variant"] == variant), 2)
                for name in ("A", "B", "both", "calls", "tokens", "seconds")
            },
        )
    write(d / "extractors.csv", rows)


if __name__ == "__main__":
    if "--live" in sys.argv:
        asyncio.run(run())
    analyze()
