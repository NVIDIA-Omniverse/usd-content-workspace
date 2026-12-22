# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render helpers and shared names for the observability tests.

Every ``test_observability_*.py`` module renders the chart through these helpers,
with the queue-policy hook Job switched on, so the hook Job is one of the pod
surfaces a value can reach. Renders are cached, so callers must not mutate what
they read.
"""

import subprocess
from functools import lru_cache
from pathlib import Path

import yaml

from tests.helm.conftest import (
    ALL_SIGNALS_ON,
    LEGACY_TELEMETRY_ON,
    METRICS_ON,
    POLICY_HOOK_ENABLE_ARGS,
    SETTINGS_ENV_PREFIX,
    TRACING_ON,
    disable_policy_hook,
)

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-consumer-service"

ENV_LOG_LEVEL = f"{SETTINGS_ENV_PREFIX}LOG_LEVEL"
ENV_SCALER_LOG_LEVEL = f"{SETTINGS_ENV_PREFIX}SCALER_LOG_LEVEL"
ENV_STRUCTURED_LOGGING = f"{SETTINGS_ENV_PREFIX}STRUCTURED_LOGGING"
ENV_SERVICE_NAME = f"{SETTINGS_ENV_PREFIX}SERVICE_NAME"
ENV_TELEMETRY_ENABLED = f"{SETTINGS_ENV_PREFIX}TELEMETRY_ENABLED"
ENV_TRACING_ENABLED = f"{SETTINGS_ENV_PREFIX}TRACING_ENABLED"
ENV_METRICS_ENABLED = f"{SETTINGS_ENV_PREFIX}METRICS_ENABLED"
ENV_TRACING_ENDPOINT = f"{SETTINGS_ENV_PREFIX}OTLP_TRACING_ENDPOINT"
ENV_METRICS_ENDPOINT = f"{SETTINGS_ENV_PREFIX}OTLP_METRICS_ENDPOINT"
ENV_TRACE_SAMPLING_RATIO = f"{SETTINGS_ENV_PREFIX}TRACE_SAMPLING_RATIO"
ENV_ACCESS_LOG_ENABLED = f"{SETTINGS_ENV_PREFIX}ACCESS_LOG_ENABLED"
ENV_ACCESS_LOG_HEADERS = f"{SETTINGS_ENV_PREFIX}ACCESS_LOG_HEADERS"
ENV_ACCESS_LOG_INCLUDE_OPERATIONS = (
    f"{SETTINGS_ENV_PREFIX}ACCESS_LOG_INCLUDE_OPERATIONS"
)
ENV_ACCESS_LOG_EXCLUDE_OPERATIONS = (
    f"{SETTINGS_ENV_PREFIX}ACCESS_LOG_EXCLUDE_OPERATIONS"
)
ENV_FORWARD_HEADERS = f"{SETTINGS_ENV_PREFIX}FORWARD_HEADERS"

# The `--set` pair that switches access records on.
ACCESS_LOGS_ON = ("observability.logging.access.enabled=true",)

# The pod surfaces a value can reach.
CONFIGMAP = "settings ConfigMap"
AUTOSCALER = "autoscaler"
HOOK_JOB = "queue-policy hook Job"
SURFACES = (CONFIGMAP, AUTOSCALER, HOOK_JOB)

# The renders whose observability rows the render-rule tests compare.
RENDERS = {
    "default": (),
    "all-signals-on": ALL_SIGNALS_ON,
    "metrics-only": METRICS_ON,
    "tracing-only": TRACING_ON,
    "legacy-on": LEGACY_TELEMETRY_ON,
}


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def _helm_args(
    extra_set: tuple[str, ...],
    set_strings: tuple[str, ...],
    set_json: tuple[str, ...] = (),
) -> list:
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    # Before the caller's own overrides: helm takes the last --set, so the
    # hook switch in POLICY_HOOK_ENABLE_ARGS, which leads extra_set, still wins.
    disable_policy_hook(args)
    for kv in extra_set:
        args.extend(["--set", kv])
    for kv in set_strings:
        args.extend(["--set-string", kv])
    for kv in set_json:
        args.extend(["--set-json", kv])
    return args


@lru_cache(maxsize=None)
def _render_result(
    set_values: tuple[str, ...] = (),
    set_strings: tuple[str, ...] = (),
    set_json: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    """
    Render the whole chart, hook Job included, with the given overrides:
    `--set`, `--set-string` and, for a map or list value, `--set-json`.

    Cached: renders are pure functions of their arguments, and many tests
    share one. Callers must not mutate what they read from the result.
    """
    return subprocess.run(
        _helm_args((*POLICY_HOOK_ENABLE_ARGS, *set_values), set_strings, set_json),
        capture_output=True,
        text=True,
    )


def render_chart(set_values=(), set_strings=(), set_json=()) -> str:
    result = _render_result(tuple(set_values), tuple(set_strings), tuple(set_json))
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def render_error(set_values=(), set_strings=(), set_json=()) -> str:
    result = _render_result(tuple(set_values), tuple(set_strings), tuple(set_json))
    assert result.returncode != 0, f"expected the render to fail:\n{result.stdout}"
    return result.stderr


def documents(set_values=(), set_strings=(), set_json=()) -> list[dict]:
    rendered = render_chart(set_values, set_strings, set_json)
    return [d for d in yaml.safe_load_all(rendered) if d]


def _one(docs: list[dict], kind: str, name_suffix: str) -> dict:
    matches = [
        d
        for d in docs
        if d["kind"] == kind and d["metadata"]["name"].endswith(name_suffix)
    ]
    assert len(matches) == 1, f"expected one {kind} named *{name_suffix}"
    return matches[0]


def _container(workload: dict) -> dict:
    [container] = workload["spec"]["template"]["spec"]["containers"]
    return container


def surface_containers(docs: list[dict]) -> dict[str, dict]:
    return {
        AUTOSCALER: _container(_one(docs, "Deployment", "-autoscaler")),
        HOOK_JOB: _container(_one(docs, "Job", "-queue-policy")),
    }


def surface_env(set_values=(), set_strings=(), set_json=()) -> dict:
    """
    Each surface's rendered env, as {name: value}. A pod's env keeps only its
    literal `value` entries: those are the ones the chart renders values into.
    """
    docs = documents(set_values, set_strings, set_json)
    env = {CONFIGMAP: dict(_one(docs, "ConfigMap", "-settings")["data"])}
    for surface, container in surface_containers(docs).items():
        env[surface] = {
            entry["name"]: entry["value"]
            for entry in container.get("env", [])
            if "value" in entry
        }
    return env


def configmap(set_values=(), set_strings=(), set_json=()) -> dict[str, str]:
    return surface_env(set_values, set_strings, set_json)[CONFIGMAP]


POD_SURFACES = (AUTOSCALER, HOOK_JOB)
