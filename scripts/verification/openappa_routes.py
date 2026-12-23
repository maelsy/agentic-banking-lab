"""Small paired routing check with synthetic inputs and no live tools."""

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.banking_agent.graph import BankingGraph
from services.common import openappa
from services.common.llm import LLMClient

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs/verification/evidence/run-20261221-openappa/routes.json"
CASES = [
    ("Привет!", "general", {}),
    ("Что ты умеешь?", "general", {}),
    ("Покажи мои счета и остатки", "accounts", {}),
    ("Покажи операции за месяц", "operations", {}),
    ("Какой у меня тип клиента?", "profile", {}),
    ("Что в моём инвестиционном портфеле?", "investments", {}),
    ("Подготовь перевод", "action", {"action": {"type": "transfer"}}),
    ("Что посмотреть в Казани?", "travel", {"travel": {"destination": "Казань"}}),
    ("Что такое кешбэк?", "general", {}),
    ("Хочу перевести деньги", "action", {}),
]


async def main():
    llm = LLMClient("routing-check")
    graph = SimpleNamespace(llm=llm)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    old = json.loads(OUT.read_text(encoding="utf8")) if OUT.exists() else {}
    if old and old["model"] != llm.model:
        raise ValueError("Use a new output path for a different model")
    stored = {(item["case"], item["gate"]): item for item in old.get("rows", [])}
    rows = []
    for index, (message, intent, extra) in enumerate(CASES):
        for gate in [False, True] if index % 2 == 0 else [True, False]:
            prior = stored.get((index, gate))
            if prior and prior["predicted"] != "LLMServiceError":
                rows.append(prior)
                continue
            os.environ["OPENAPPA_ENABLED"] = str(gate).lower()
            state = dict(message=message, **extra)
            start = time.perf_counter()
            try:
                with openappa.turn("fixture", str(index)):
                    route = await BankingGraph.classify(graph, state)
                predicted = route["intent"]
                template = None
                if gate:
                    # Only inspect template routing. No actual customer or tool data.
                    generate = AsyncMock(return_value=SimpleNamespace(message="fixture"))
                    dummy = SimpleNamespace(llm=SimpleNamespace(generate_json=generate))
                    result = await BankingGraph.compose_response(
                        dummy, dict(state, **route, response="fixture")
                    )
                    template = result.get("data", {}).get("response_mode") == "template"
            except Exception as exc:
                predicted = type(exc).__name__
                template = None
            rows.append(
                dict(
                    first_error=prior["predicted"] if prior else None,
                    case=index,
                    message=message,
                    gate=gate,
                    expected=intent,
                    predicted=predicted,
                    template=template,
                    seconds=round(time.perf_counter() - start, 3),
                )
            )
            OUT.write_text(
                json.dumps(
                    dict(
                        model=llm.model,
                        rows=rows
                        + [
                            item
                            for k, item in stored.items()
                            if k not in {(r["case"], r["gate"]) for r in rows}
                        ],
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf8",
            )
            print(index, gate, predicted, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
