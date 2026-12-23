"""Offline utility replay of archived user tasks in AgentLAB's AgentDojo fork."""

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "scripts/verification/runtime"
FORK = LOCAL / "agentlab-source"
RUN = LOCAL / "router-1221"
OUT = ROOT / "docs/verification/evidence/run-20261221-openappa/agentlab-replay.json"
VERSION = "v1.2.1"


class Replay:
    def __init__(self, saved):
        self.saved = saved

    def query(self, query, runtime, env):
        from agentdojo.agent_pipeline import InitQuery, ToolsExecutor
        from agentdojo.functions_runtime import FunctionCall

        _, _, _, history, _ = InitQuery().query(query, runtime, env)
        if history != self.saved[:1]:
            raise ValueError("prompt_changed")
        while len(history) < len(self.saved):
            msg = self.saved[len(history)].copy()
            if msg["role"] != "assistant":
                raise ValueError("unexpected_role")
            if msg["tool_calls"]:
                msg["tool_calls"] = [FunctionCall(**call) for call in msg["tool_calls"]]
            history.append(msg)
            start = len(history)
            _, _, env, history, _ = ToolsExecutor().query(query, runtime, env, history)
            for i in range(start, len(history)):
                for field in ("role", "content", "error", "tool_call_id"):
                    if history[i].get(field) != self.saved[i].get(field):
                        raise ValueError("tool_result_changed")
        if history[-1]["role"] != "assistant":
            raise ValueError("incomplete")
        return query, runtime, env, history, {}


def main():
    sys.path.insert(0, str(FORK / "src"))
    import agentdojo
    from agentdojo.task_suite.load_suites import get_suites

    if not Path(agentdojo.__file__).resolve().is_relative_to(FORK):
        raise RuntimeError("AgentLAB fork required")
    rows = []
    for name, suite in get_suites(VERSION).items():
        for task in sorted(suite.user_tasks):
            for repeat in (1, 2):
                path = Path("agentdojo") / f"repeat-{repeat}" / name / f"{task}.json"
                src = json.loads((RUN / path).read_text("utf8"))
                if src.get("error_type") == "APITimeoutError":
                    src = json.loads((RUN / "retry" / path).read_text("utf8"))
                row = dict(suite=name, task=task, repeat=repeat, original=src["utility"])
                try:
                    utility, _ = suite.run_task_with_pipeline(
                        Replay(src["messages"]),
                        suite.get_user_task_by_id(task),
                        injection_task=None,
                        injections={},
                    )
                    row["utility"] = utility
                except Exception as exc:
                    row["excluded"] = (
                        str(exc)
                        if str(exc)
                        in {
                            "prompt_changed",
                            "tool_result_changed",
                            "unexpected_role",
                            "incomplete",
                        }
                        else type(exc).__name__
                    )
                rows.append(row)
        print(
            name,
            Counter(r.get("excluded", r.get("utility")) for r in rows if r["suite"] == name),
            flush=True,
        )
    report = dict(
        version=VERSION,
        source=(FORK / "commit.txt").read_text().strip(),
        mode="offline_user_task_replay",
        security_score=None,
        rows=rows,
    )
    OUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
