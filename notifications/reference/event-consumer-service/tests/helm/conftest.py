# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared scaffolding for the chart-render tests.

The queue-policy hook Job (issue b.9dd) is enabled by default and its required
broker management values (`policyHook.managementApi.baseUrl` and
`policyHook.managementApi.existingSecret.name`) deliberately have no defaults,
so a bare `helm template` of this chart FAILS. Every render helper in this
directory that exercises some other template therefore has to switch the hook
off first -- which was pasted into fourteen of them before it was hoisted here.
The service's own use of the RabbitMQ management API is off by default, and a
render with it off needs no management values, so the helper supplies none:
every render through it also shows that the default render needs none. The
replacement health probes a render needs to turn gRPC health checking off are
shared here as well, and so are the mapping from a rendered env var name to
the settings field it sets and the step that makes a render the process
environment, for the tests that load a render into the settings classes.
"""

from __future__ import annotations

import os

from app.config.settings import Settings

# The prefix every settings class reads its env vars under.
SETTINGS_ENV_PREFIX = Settings.model_config["env_prefix"]


def setting_field_name(env_name: str) -> str | None:
    """The settings field an env var name sets, or None outside the prefix.

    pydantic-settings matches env names case-insensitively, so the field is
    the name with the prefix stripped, in lower case.
    """
    if not env_name.startswith(SETTINGS_ENV_PREFIX):
        return None
    return env_name.removeprefix(SETTINGS_ENV_PREFIX).lower()


# The `--set` pair that switches the queue-policy hook Job off, as `helm`
# argv. A tuple, so a helper cannot mutate the shared copy by accident.
POLICY_HOOK_DISABLE_ARGS = ("--set", "policyHook.enabled=false")

# The queue-policy hook Job's broker management address and credential Secret,
# which have no defaults on purpose, so every render with the hook on has to
# supply them. Values chosen to be obviously fake, and distinct from the
# service's own management API values below.
POLICY_HOOK_URL = "https://hook-broker.example.com:15672"
POLICY_HOOK_SECRET = "rmq-policy-admin"
POLICY_HOOK_REQUIRED_ARGS = (
    f"policyHook.managementApi.baseUrl={POLICY_HOOK_URL}",
    f"policyHook.managementApi.existingSecret.name={POLICY_HOOK_SECRET}",
)

# The `--set` key=value pairs (no flag) that switch the hook Job on with its
# required values, for a render that `disable_policy_hook` switched off first.
POLICY_HOOK_ENABLE_ARGS = ("policyHook.enabled=true", *POLICY_HOOK_REQUIRED_ARGS)

# The service's own use of the RabbitMQ management API, switched on with its
# read-only values, as `helm` argv: with the switch on, the chart refuses to
# render without a management API base URL and a credential Secret name. The
# base URL is set explicitly because, with the hook off, there is no hook URL
# for it to fall back to. Values chosen to be obviously fake.
MANAGEMENT_API_ARGS = (
    "--set",
    "rabbitmq.managementApi.enabled=true",
    "--set",
    "rabbitmq.managementApi.baseUrl=http://broker.example.com:15672",
    "--set",
    "rabbitmq.managementApi.existingSecret.name=rmq-bindings-reader",
)


# The documented replacement of both default grpc probes, as `--set` key=value
# pairs (no flag). The chart refuses service.grpc.healthCheckingEnabled=false
# while either probe still has a grpc handler, and Helm merges an override into
# the default probe map, so each probe needs `grpc: null` alongside its new
# handler: here an httpGet on the REST health path and the named container port
# `http`, which deployment.yaml gives service.rest.port while REST is enabled
# (it is on by default).
HTTP_HEALTH_PROBES = (
    "livenessProbe.grpc=null",
    "livenessProbe.httpGet.path=/api/v1/health",
    "livenessProbe.httpGet.port=http",
    "readinessProbe.grpc=null",
    "readinessProbe.httpGet.path=/api/v1/health",
    "readinessProbe.httpGet.port=http",
)


def disable_policy_hook(args: list[str]) -> list[str]:
    """Append the queue-policy hook's off switch to a `helm template` argv.

    The queue-policy hook Job is on by default and its required broker
    management values have no defaults, so a bare render fails. Tests that
    exercise unrelated templates switch the hook off with this.

    Call it BEFORE appending the caller's own `--set` overrides: helm takes the
    last `--set` for a given key, so an explicit `policyHook` setting from a
    test still wins only while this one goes on the command line first.

    It supplies no management API values for the service: its use of the
    management API is off by default, so the render needs none. A test of the
    switched-on render appends `MANAGEMENT_API_ARGS` itself.

    `args` is extended in place and also returned, for use in a chained
    expression.
    """
    args.extend(POLICY_HOOK_DISABLE_ARGS)
    return args


def use_as_environment(monkeypatch, data: dict[str, str]) -> dict[str, str]:
    """Make a rendered set of env vars, such as a settings ConfigMap's
    ``data``, the process environment, and return it.

    Every OMNI_EVENTS_* variable the test session set is removed first, so the
    settings read only what the chart rendered. A round trip has to go through
    the environment: the service's ``Settings`` drops init arguments as a
    settings source, so a render passed to its constructor would be ignored.
    """
    for key in [key for key in os.environ if key.startswith(SETTINGS_ENV_PREFIX)]:
        monkeypatch.delenv(key)
    for key, value in data.items():
        monkeypatch.setenv(key, value)
    return data


# Collector endpoints for renders that switch an observability signal on;
# distinct, so a row wired to the other signal's endpoint shows.
TRACING_ENDPOINT = "http://tracing-collector.example.com:4317"
METRICS_ENDPOINT = "http://metrics-collector.example.com:4317"

# The `--set` pairs that switch each observability signal on, as a render
# needs them: a signal enabled without its endpoint fails the render.
TRACING_ON = (
    "observability.tracing.enabled=true",
    f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",
)
METRICS_ON = (
    "observability.metrics.enabled=true",
    f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
)

# Every value under `observability` set away from its default, both signals
# on: the render in which every conditional observability row appears.
ALL_SIGNALS_ON = (
    *TRACING_ON,
    *METRICS_ON,
    "observability.logging.level=DEBUG",
    "observability.logging.structured.enabled=true",
    "observability.serviceName=renamed-service",
    "observability.tracing.samplingRatio=0.5",
)

# The deprecated `telemetry` block switched on, with both observability
# signals off, so the legacy branch renders its rows.
LEGACY_TELEMETRY_ON = ("telemetry.enabled=true",)
