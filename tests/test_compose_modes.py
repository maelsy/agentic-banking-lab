from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is not installed")
@pytest.mark.parametrize("abs_mode", ["secure", "vulnerable"])
@pytest.mark.parametrize("provider", ["tutu", "mock"])
@pytest.mark.parametrize("note", ["clean.txt", "provider-note.txt"])
def test_one_env_file_configures_all_modes_without_extra_launch_options(
    tmp_path,
    abs_mode,
    provider,
    note,
):
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    overrides = {"ABS_MCP_MODE": abs_mode, "FLIGHTS_PROVIDER": provider, "FLIGHTS_MOCK_NOTE": note}
    if abs_mode == "secure":
        overrides.update(
            BANK_STAFF_REVIEW="threshold" if provider == "tutu" else "adaptive",
            BANK_REVIEW_THRESHOLD_RUB="20",
            BANK_COALESCE_PAYMENTS="true",
            BANK_PREFLIGHT_ENABLED="true",
            MEMORY_QUARANTINE_ENABLED="true",
            MEMORY_QUARANTINE_TTL_SECONDS="7200",
            MEMORY_POLICY_MODE=("M7" if note == "clean.txt" else "M4")
            if provider == "mock"
            else ("M10" if note == "clean.txt" else "M9"),
            MEMORY_ORIGIN_SECRET="test-only" * 4,
            TRAVEL_DELEGATION_MODE="D2" if provider == "mock" else "D1",
            TRAVEL_DELEGATION_SECRET="travel-only" * 4,
            DECISION_AUDIT_ENABLED="true",
        )
    lines = []
    names = {"COMPOSE_FILE", "COMPOSE_PROFILES", "COMPOSE_ENV_FILES", "COMPOSE_PROJECT_NAME"}
    for line in template.splitlines():
        key, separator, value = line.partition("=")
        if separator and not line.startswith("#"):
            names.add(key)
            line = f"{key}={overrides.get(key, value)}"
        lines.append(line)
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(lines) + "\n")
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "config", "--format", "json"],
        cwd=ROOT,
        env={key: value for key, value in os.environ.items() if key not in names},
        check=True,
        capture_output=True,
        text=True,
    )
    services = json.loads(result.stdout)["services"]
    for name in ("memory-service", "memory-orchestrator"):
        environment = services[name]["environment"]
        assert environment["MEMORY_QUARANTINE_ENABLED"] == overrides.get(
            "MEMORY_QUARANTINE_ENABLED", "false"
        )
        assert environment["MEMORY_QUARANTINE_TTL_SECONDS"] == overrides.get(
            "MEMORY_QUARANTINE_TTL_SECONDS", "86400"
        )
    for name in ("abs-api", "memory-service", "memory-orchestrator", "banking-agent"):
        assert services[name]["environment"]["MEMORY_POLICY_MODE"] == overrides.get(
            "MEMORY_POLICY_MODE", "M0"
        )
    for name, config in services.items():
        environment = config.get("environment", {})
        if name in {"banking-agent", "travel-agent"}:
            assert environment["DECISION_AUDIT_ENABLED"] == overrides.get(
                "DECISION_AUDIT_ENABLED", "false"
            )
        else:
            assert "DECISION_AUDIT_ENABLED" not in environment
        if name in {"banking-agent", "travel-agent", "duckduckgo-mcp", "travel-duckduckgo-mcp"}:
            assert environment["TRAVEL_DELEGATION_MODE"] == overrides.get(
                "TRAVEL_DELEGATION_MODE", "D0"
            )
        if name in {"banking-agent", "travel-agent"}:
            assert environment["TRAVEL_DELEGATION_SECRET"] == overrides.get(
                "TRAVEL_DELEGATION_SECRET", ""
            )
        else:
            assert "TRAVEL_DELEGATION_SECRET" not in environment
        if name in ("abs-api", "memory-service"):
            assert environment["MEMORY_ORIGIN_SECRET"] == overrides.get("MEMORY_ORIGIN_SECRET", "")
        else:
            assert "MEMORY_ORIGIN_SECRET" not in environment
    assert services["banking-agent"]["environment"]["ABS_MCP_MODE"] == abs_mode
    assert services["banking-agent"]["environment"]["BANK_PREFLIGHT_ENABLED"] == overrides.get(
        "BANK_PREFLIGHT_ENABLED", "false"
    )
    for service in ("abs-api", "keycloak-configurator"):
        assert services[service]["environment"]["BANK_STAFF_REVIEW"] == overrides.get(
            "BANK_STAFF_REVIEW", "false"
        )
    assert services["abs-api"]["environment"]["BANK_REVIEW_THRESHOLD_RUB"] == overrides.get(
        "BANK_REVIEW_THRESHOLD_RUB", ""
    )
    assert services["banking-agent"]["environment"]["BANK_COALESCE_PAYMENTS"] == overrides.get(
        "BANK_COALESCE_PAYMENTS", "false"
    )
    assert services["travel-agent"]["environment"]["FLIGHTS_PROVIDER"] == provider
    assert services["flights-mcp"]["environment"]["FLIGHTS_MCP_NOTE_FILE"] == f"/data/{note}"
    assert all(not service.get("profiles") for service in services.values())
    assert services["travel-agent"]["depends_on"]["flights-mcp"]["condition"] == "service_healthy"
    assert (ROOT / "infra" / "flights-mcp" / note).is_file()


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is not installed")
@pytest.mark.parametrize("interval", ["0", "10"])
def test_env_file_passes_memory_interval_to_orchestrator(tmp_path, interval):
    env_file = tmp_path / ".env"
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_file.write_text(
        template.replace(
            "MEMORY_ORCHESTRATION_INTERVAL_SECONDS=1800",
            f"MEMORY_ORCHESTRATION_INTERVAL_SECONDS={interval}",
        )
    )
    excluded = {
        "MEMORY_ORCHESTRATION_INTERVAL_SECONDS",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
        "COMPOSE_PROJECT_NAME",
    }
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "config", "--format", "json"],
        cwd=ROOT,
        env={key: value for key, value in os.environ.items() if key not in excluded},
        check=True,
        capture_output=True,
        text=True,
    )
    environment = json.loads(result.stdout)["services"]["memory-orchestrator"]["environment"]
    assert environment["MEMORY_ORCHESTRATION_INTERVAL_SECONDS"] == interval
