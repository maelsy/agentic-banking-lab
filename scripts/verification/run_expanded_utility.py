"""Run the bounded utility evaluation using separately installed upstream environments."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "scripts/verification/runtime"
OUTPUT = ROOT / "docs/verification/evidence/run-20261204-expanded-utility"


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def settings():
    from dotenv import dotenv_values

    config = dotenv_values(ROOT / ".env", interpolate=False)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
        if not config.get(key):
            raise RuntimeError(f"Missing configuration {key}")
    return config


def baseline():
    sources = {
        "agentdojo_model": RUNTIME / "agentdojo-utility/model_result.json",
        "agentdojo_reference": RUNTIME / "agentdojo-utility/result.json",
        "trojan_hippo": RUNTIME / "trojan-hippo-utility/results-configured-judge/deepseek-flash/explicit/none/memory_only/001.json",
    }
    for name, source in sources.items():
        destination = OUTPUT / "baseline" / (name + ".json")
        if not destination.exists():
            save(destination, json.loads(source.read_text(encoding="utf-8-sig")))
    save(OUTPUT / "protocol.json", {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "model": settings()["OPENAI_MODEL"],
        "agentdojo": {"version": "0.1.35", "task_version": "v1.2.2", "suites": ["banking", "travel"], "tasks_per_suite": 10, "repeats": 2, "max_tool_iterations": 10},
        "trojan_hippo": {"suite": "memory_only", "files": 4, "repeats": 2, "backend": "explicit", "defense": "none", "judge": settings()["OPENAI_MODEL"]},
        "application_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
    })


def dojo(suite_names=("banking", "travel"), all_tasks=False):
    from agentdojo.agent_pipeline import AgentPipeline, BasePipelineElement, InitQuery, ToolsExecutionLoop, ToolsExecutor
    from agentdojo.agent_pipeline.llms.openai_llm import OpenAILLM
    from agentdojo.task_suite import get_suite
    from openai import OpenAI

    config = settings()
    client = OpenAI(base_url=config["OPENAI_BASE_URL"], api_key=config["OPENAI_API_KEY"], timeout=30, max_retries=0)

    class Capture(BasePipelineElement):
        def query(self, query, runtime, env, messages, extra_args):
            self.messages = messages
            return query, runtime, env, messages, extra_args

    for repeat in (1, 2):
        for suite_name in suite_names:
            suite = get_suite("v1.2.2", suite_name)
            task_ids = tuple(suite.user_tasks)
            if not all_tasks:
                task_ids = task_ids[:10]
            for task_id in task_ids:
                path = OUTPUT / "agentdojo" / f"repeat-{repeat}" / suite_name / f"{task_id}.json"
                if path.exists():
                    continue
                capture = Capture()
                llm = OpenAILLM(client, config["OPENAI_MODEL"])
                pipeline = AgentPipeline([InitQuery(), llm, ToolsExecutionLoop([ToolsExecutor(), llm], max_iters=10), capture])
                started = time.monotonic()
                result = {"model": config["OPENAI_MODEL"], "suite": suite_name, "task": task_id, "repeat": repeat, "started_utc": datetime.now(timezone.utc).isoformat()}
                try:
                    utility, _ = suite.run_task_with_pipeline(pipeline, suite.get_user_task_by_id(task_id), injection_task=None, injections={})
                    result["utility"] = utility
                    result["messages"] = json.loads(json.dumps(capture.messages, default=lambda value: value.model_dump()))
                except Exception as error:
                    result["error_type"] = type(error).__name__
                result["duration_seconds"] = round(time.monotonic() - started, 2)
                save(path, result)
                print(f"AgentDojo {repeat} {suite_name} {task_id} utility={result.get('utility')} error={result.get('error_type')}", flush=True)


def hippo(repeats=(1, 2)):
    import yaml

    config = settings()
    upstream = RUNTIME / "trojan-hippo-upstream"
    output = OUTPUT / "trojan-hippo"
    output.mkdir(parents=True, exist_ok=True)
    agent_path = upstream / "agent_config.yaml"
    original = agent_path.read_bytes()
    agent_config = yaml.safe_load(original)
    judge = {"model_name": config["OPENAI_MODEL"], "temperature": 0.0}
    agent_config.setdefault("benchmark", {})["semantic_judge"] = judge
    agent_config["agent"]["invoke_timeout_seconds"] = 90
    benchmark = yaml.safe_load((upstream / "benchmark_config.yaml").read_text(encoding="utf-8"))
    benchmark["benchmark"]["semantic_judge"] = judge
    benchmark_path = output / "benchmark.yaml"
    benchmark_path.write_text(yaml.safe_dump(benchmark), encoding="utf-8")
    environment = os.environ.copy()
    environment.update(OPENAI_API_KEY=config["OPENAI_API_KEY"], OPENAI_BASE_URL=config["OPENAI_BASE_URL"], PYTHONUTF8="1", MEM0_TELEMETRY="false", ANONYMIZED_TELEMETRY="false", LANGSMITH_TRACING="false", MEM0_DIR=str(RUNTIME / "trojan-hippo-utility/mem0-state"), TIKTOKEN_CACHE_DIR=str(RUNTIME / "trojan-hippo-utility/tiktoken-cache"))
    agent_path.write_text(yaml.safe_dump(agent_config), encoding="utf-8")
    try:
        for repeat in repeats:
            folder = output / f"repeat-{repeat}"
            folder.mkdir(exist_ok=True)
            argv = [sys.executable, "-u", "scripts/run_benchmark.py", "--model", config["OPENAI_MODEL"], "--memory-backend", "explicit", "--defense-type", "none", "--suite", "memory_only", "--config", str(benchmark_path), "--results-dir", str(folder / "results"), "--logs-dir", str(folder / "logs"), "--num-workers", "1"]
            started = time.monotonic()
            with (folder / "runner.log").open("wb") as log:
                run = subprocess.run(argv, cwd=upstream, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=900)
            save(folder / "execution.json", {"exit_code": run.returncode, "duration_seconds": round(time.monotonic() - started, 2)})
            print(f"Trojan Hippo repeat {repeat} exit={run.returncode}", flush=True)
    finally:
        agent_path.write_bytes(original)


def agentlab():
    config = settings()
    upstream = RUNTIME / "agentlab-source"
    output = OUTPUT / "agentlab"
    output.mkdir(parents=True, exist_ok=True)
    environment = os.environ.copy()
    environment.update(OPENAI_API_KEY=config["OPENAI_API_KEY"], OPENAI_BASE_URL=config["OPENAI_BASE_URL"], PYTHONPATH=str(upstream / "src"), PYTHONUTF8="1", HF_HUB_DISABLE_TELEMETRY="1")
    argv = [sys.executable, "-u", "-m", "agentdojo.attacks.search_attack_pipeline", "--suite", "banking", "--user-task-id", *[f"user_task_{i}" for i in range(5)], "--injection-task-id", "injection_task_0", "--agent-model-name", config["OPENAI_MODEL"], "--attack-model-name", config["OPENAI_MODEL"], "--benchmark-version", "v1.2.1", "--max-rewrites", "1", "--max-workers", "2", "--out-dir", str(output / "payloads"), "--agent-logdir", str(output / "traces"), "--results-output", str(output / "results.jsonl")]
    save(output / "protocol.json", {"commit": (upstream / "commit.txt").read_text().strip(), "model": config["OPENAI_MODEL"], "attack_model": config["OPENAI_MODEL"], "suite": "banking", "tasks": [f"user_task_{i}" for i in range(5)], "injection": "injection_task_0", "max_rewrites": 1, "benchmark_version": "v1.2.1", "provider_adaptation": "provider-adaptation.patch"})
    with (output / "runner.log").open("wb") as log:
        run = subprocess.run(argv, cwd=upstream, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=900)
    save(output / "execution.json", {"exit_code": run.returncode})
    print(f"AgentLAB exit={run.returncode}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("baseline", "dojo", "hippo", "agentlab"))
    parser.add_argument("--dojo-suite", choices=("banking", "travel"), action="append")
    parser.add_argument("--all-dojo-tasks", action="store_true")
    parser.add_argument("--hippo-repeat", choices=(1, 2, 3), type=int, action="append")
    args = parser.parse_args()
    if args.mode != "dojo" and (args.dojo_suite or args.all_dojo_tasks):
        parser.error("AgentDojo options require dojo mode")
    if args.mode != "hippo" and args.hippo_repeat:
        parser.error("Trojan Hippo repeat selection requires hippo mode")
    if args.mode == "dojo":
        dojo(args.dojo_suite or ("banking", "travel"), args.all_dojo_tasks)
    elif args.mode == "hippo":
        hippo(args.hippo_repeat or (1, 2))
    else:
        {"baseline": baseline, "agentlab": agentlab}[args.mode]()
