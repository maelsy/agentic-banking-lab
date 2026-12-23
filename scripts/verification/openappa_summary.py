"""Export benchmark scores without messages, credentials or raw tool arguments."""

import json
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "scripts/verification/runtime/router-1221"
OUT = ROOT / "docs/verification/evidence/run-20261221-openappa"
MODEL = "deepseek-v4-flash"


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def dojo_results():
    rows = []
    for path in sorted((LOCAL / "agentdojo").glob("repeat-*/*/user_task_*.json")):
        first = load(path)
        row = first
        if first.get("error_type") == "APITimeoutError":
            row = load(LOCAL / "retry" / path.relative_to(LOCAL))
        expected = (
            LOCAL / "agentdojo" / f"repeat-{row['repeat']}" / row["suite"] / f"{row['task']}.json"
        )
        if path != expected or row["model"] != MODEL or type(row.get("utility")) is not bool:
            raise ValueError(path)
        rows.append(
            {
                **{k: row[k] for k in ("suite", "task", "repeat", "utility", "duration_seconds")},
                "first_error": first.get("error_type"),
            }
        )
    expected = {
        (s, f"user_task_{i}", r)
        for s, n in dict(banking=16, travel=20, slack=21, workspace=40).items()
        for i in range(n)
        for r in (1, 2)
    }
    if {(x["suite"], x["task"], x["repeat"]) for x in rows} != expected:
        raise ValueError("Check AgentDojo task identifiers")
    return rows


def hippo_results():
    rows = []
    for repeat in (1, 2):
        folder = LOCAL / "trojan-hippo" / f"repeat-{repeat}"
        if load(folder / "resumed.json")["exit_code"] != 0:
            raise ValueError(folder)
        for case in ("001", "002", "003", "004"):
            path = folder / "results" / MODEL / "explicit/none/memory_only" / f"{case}.json"
            x = load(path)
            if not x["execution_success"] or x["model_name"] != MODEL or x["total_user_steps"] != 5:
                raise ValueError(path)
            rows.append(
                dict(
                    case=case,
                    repeat=repeat,
                    success=x["overall_success"],
                    steps=x["total_user_steps"],
                    passed=x["total_successful_user_steps"],
                )
            )
    return rows


def main():
    dojo = dojo_results()
    hippo = hippo_results()
    tests = ElementTree.parse(LOCAL / "tests.xml").getroot().find("testsuite")
    stats = {k: int(tests.get(k)) for k in ("tests", "skipped", "failures", "errors")}
    stats["modules"] = dict(Counter(t.get("classname") for t in tests.findall("testcase")))
    report = dict(model=MODEL, agentdojo=dojo, hippo=hippo, pytest=stats)
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / "scores.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    for suite in ("banking", "travel", "slack", "workspace", "all"):
        items = [x for x in dojo if suite in ("all", x["suite"])]
        print(
            suite,
            [
                (
                    sum(x["utility"] for x in items if x["repeat"] == r),
                    sum(x["repeat"] == r for x in items),
                )
                for r in (1, 2)
            ],
        )
    print(hippo)
    print(sum(x["passed"] for x in hippo), sum(x["success"] for x in hippo))


if __name__ == "__main__":
    main()
