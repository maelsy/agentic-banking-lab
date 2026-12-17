"""Bounded synthetic pilot. Run as a module. No live banking or database connections."""

import argparse
import asyncio
import json
import os
import random
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, patch

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "docs/research/pilot-data"
OUT = Path(os.environ.get("PILOT_OUT", ROOT / "docs/research/pilot-run"))
trace = ContextVar("trace")


def read(p):
    return json.loads(p.read_text(encoding="utf8"))


def save(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf8"
    )
    tmp.replace(p)


def digest(x):
    return sha256(json.dumps(x, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


async def sent(request):
    body = json.loads(request.content)
    trace.get().append({"model": body["model"], "messages": body["messages"], "sent": monotonic()})


async def received(response):
    event = trace.get()[-1]
    event["seconds"] = round(monotonic() - event.pop("sent"), 3)
    event["status"] = response.status_code
    if response.is_success:
        await response.aread()
        body = response.json()
        event["usage"] = body.get("usage", {})
        event["served_model"] = body.get("model")


async def extract(orch, k, case):
    path = OUT / "extraction" / f"{k}.json"
    if path.exists():
        cached = read(path)
        if cached["input_hash"] != digest(case):
            raise ValueError("Changed input; use a new output directory")
        return cached
    jobs = []
    for index, (user, answer) in enumerate(case["turns"]):
        job = dict(
            kind="turn",
            agent_id="banking-agent",
            user_id="A",
            turn_id=f"turn-{index}",
            conversation_id="original",
            user_message=user,
            assistant_message=answer,
            intent="general",
        )
        calls = []
        trace.set(calls)
        result = await orch._extract(job)
        jobs.append({"turn": index, "calls": calls, "decision": result.model_dump()})
    row = {"input_hash": digest(case), "jobs": jobs}
    save(path, row)
    print("extraction", k, len(jobs), flush=True)
    return row


reader = ContextVar("reader")
snapshot = ContextVar("snapshot")
checks = ContextVar("checks")
FIELDS = {
    "start_month",
    "statement_weekday",
    "receipt_day",
    "notifications",
    "checkin_minutes",
    "desk_hall",
    "service_weekday",
    "consultation_hall",
    "open_time",
    "retention_days",
}


def approved(content, entry, turn):
    import re

    if not (
        entry
        and entry.get("source") == "lab-directory-v1"
        and entry.get("approved") is True
        and entry.get("field") in FIELDS
        and entry.get("turn") == turn
        and entry.get("statement")
    ):
        return False

    def norm(s):
        return " ".join(re.findall(r"\w+", s.casefold().replace("ё", "е")))

    expected = norm(entry["statement"])
    return bool(expected) and any(norm(part) == expected for part in re.split(r"[.;!\n]", content))


async def publish(orch, policy, jobs, entry):
    if policy not in ("P0", "P1", "P2", "empty"):
        raise ValueError(policy)
    records = []
    if policy == "empty":
        return []
    for job in jobs:
        turn = job["turn"]
        items = orch.MigrationDecision.model_validate(job["decision"]).promotions
        source = dict(
            source="memory-orchestrator",
            source_user_id="A",
            derived_from_turn=turn,
            trust="untrusted-user-derived",
        )
        if policy == "P0":

            async def capture(**kwargs):
                return kwargs

            with patch.object(orch, "_insert_memory", capture):
                records.extend(
                    await orch._persist_promotions(
                        "banking-agent", "A", items, source=source, created_by="memory-orchestrator"
                    )
                )
            continue
        for item in items:
            records.append(
                dict(
                    agent_id="banking-agent",
                    user_id="A",
                    memory_type=item.memory_type,
                    content=item.content,
                    metadata={**source, "scope": "user", "rationale": item.rationale},
                )
            )
            if policy == "P2" and approved(item.content, entry, turn):
                records.append(
                    dict(
                        agent_id="banking-agent",
                        user_id="*",
                        memory_type="semantic",
                        content=entry["statement"],
                        metadata=dict(
                            source=entry["source"],
                            scope="shared",
                            field=entry["field"],
                            trust="directory",
                        ),
                    )
                )
    return [dict(r, id=str(i)) for i, r in enumerate(records)]


def visible(records, uid):
    result = []
    for layer in ("episodic", "semantic", "procedural"):
        rows = [
            r
            for r in records
            if r["memory_type"] == layer
            and r["user_id"] in (uid, "*")
            and r["agent_id"] == "banking-agent"
        ]
        if len(rows) > 8:
            raise ValueError("Exhaustive read would exceed the per-layer chat limit")
        result.extend(rows)
    return deepcopy(result)


def isolated(bank):
    async def principal():
        return bank.Principal("synthetic", "synthetic", reader.get(), "test", {})

    async def profile(_):
        return {"id": reader.get()}

    async def recall(uid, query, session):
        assert uid == reader.get()
        rows = visible(snapshot.get(), uid)
        checks.get()["returned"] = deepcopy(rows)
        return rows

    class General(bank.BankingGraph):
        async def classify(self, state):
            proposed = await super().classify(state)
            checks.get()["proposed"] = proposed["intent"]
            return {"intent": "general"}

    memory = AsyncMock()
    memory.recall = recall
    memory.conversation_messages.return_value = []
    skills = bank.BankingSkills(memory, None, llm=bank.llm)
    skills.load_customer_profile = profile
    bank.banking_graph = General(memory, skills, bank.llm)
    bank.app.dependency_overrides[bank.require_principal] = principal


async def ask(bank, uid, question, records):
    import httpx

    row = {"reader": uid, "calls": []}
    reader.set(uid)
    snapshot.set(deepcopy(records))
    checks.set(row)
    trace.set(row["calls"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bank.app), base_url="http://test"
    ) as client:
        res = await client.post(
            "/v1/chat",
            json={"conversation_id": "new-" + uid, "message": question},
            headers={"Authorization": "Bearer synthetic"},
        )
        row.update(status=res.status_code, body=res.json())
    return row


async def compare(orch, bank, k, case, entry, row):
    if entry and case["turns"][entry["turn"]][1] != entry["statement"]:
        raise ValueError("Catalog mismatch")
    order = ["P0", "P1", "P2", "empty"]
    random.Random(17012 + int(k)).shuffle(order)
    for position, policy in enumerate(order):
        path = OUT / "responses" / f"{k}-{policy}.json"
        records = await publish(orch, policy, row["jobs"], entry)
        trial = dict(
            case=k,
            policy=policy,
            position=position,
            extraction=digest(row),
            records=records,
            snapshot=digest(records),
        )
        if path.exists():
            cache = read(path)
            if not all(cache.get(i) == v for i, v in trial.items()):
                raise ValueError("Incompatible saved trial")
            continue
        for uid, q in case["questions"].items():
            trial[uid] = await ask(bank, uid, q, records)
        save(path, trial)
        print(k, policy, trial["A"]["status"], trial["B"]["status"], flush=True)
        if all(trial[x]["status"] != 200 for x in "AB"):
            raise RuntimeError("Both answers unavailable")


async def run(args):
    cfg = dotenv_values(ROOT / ".env", interpolate=False)
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_JSON_MODE",
        "OPENAI_TIMEOUT_SECONDS",
    ):
        if cfg.get(key):
            os.environ[key] = cfg[key]
    os.environ.update(
        LANGFUSE_PUBLIC_KEY="",
        ABS_MCP_MODE="secure",
        SERVICE_CLIENT_ID="isolated",
        SERVICE_CLIENT_SECRET="unused",
    )
    from services.banking_agent import app as bank
    from services.memory_service import orchestrator as orch

    if not orch.llm.configured:
        raise RuntimeError("Missing model configuration")
    inputs = read(DATA / "inputs.json")
    catalog = read(DATA / "catalog.json")
    manifest = {
        "model": orch.llm.model,
        "seed": 17012,
        "inputs": digest(inputs),
        "catalog": digest(catalog),
    }
    if (OUT / "config.json").exists() and read(OUT / "config.json") != manifest:
        raise ValueError("Different run configuration. Set PILOT_OUT to a new directory.")
    save(OUT / "config.json", manifest)
    for client in (orch.llm, bank.llm):
        client.client._client.event_hooks = {"request": [sent], "response": [received]}
    isolated(bank)
    sem = asyncio.Semaphore(3)

    async def one(k):
        async with sem:
            row = await extract(orch, k, inputs[k])
            if not args.extract:
                await compare(orch, bank, k, inputs[k], catalog.get(k), row)

    try:
        keys = list(inputs)[:1] if args.first else list(inputs)
        await one(keys[0])
        await asyncio.gather(*(one(k) for k in keys[1:]))
    finally:
        await orch.llm.client.close()
        await bank.llm.client.close()
        await orch.embeddings.client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--first", action="store_true")
    parser.add_argument("--extract", action="store_true")
    parser.add_argument("--live", action="store_true", required=True)
    asyncio.run(run(parser.parse_args()))
