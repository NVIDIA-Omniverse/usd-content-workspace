# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every declared setting reaches the chart or is recorded as fixed on purpose.

The chart surface grew one batch at a time, and each batch recorded the
settings it left out as out of scope. Nothing forced the set closed, so a
`notification_common` bump that added a `CommonSettings` field landed with no
chart value and nobody noticed: the field was simply stuck at its code default
in every Kubernetes deployment. The reverse check, that every rendered key
names a declared field, lives in test_stream_cap_settings_template.py.

A field of `Settings` (which includes the inherited `CommonSettings`) or
`AuthSettings` is covered when the service pod's environment carries it --
the settings ConfigMap's `data`, or the service container's own `env` list --
or, for `Settings` only, when the permissions YAML file supplies it, since only
`Settings` reads that file. A `ScalerSettings` field is covered when the
autoscaler container's `env` list carries it. Otherwise the field must be in
NOT_CHART_SETTABLE with the reason it is fixed.

The autoscaler and the queue-policy hook Job also read a few `CommonSettings`
fields, through notification-common's shared logging setup, which the
per-class check above cannot see: `CommonSettings` is covered through the
service pod's `Settings`. Those reads are listed in AUTOSCALER_COMMON_READS,
and each must be an explicit `env` entry of both pods' containers.

The rendered keys are the union over the renders that change which keys
appear, and the manifests are parsed structurally: the templates' comments
mention key names, so a text scan would count a key that is never rendered.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from notification_common.config.auth_settings import AuthSettings
from notification_common.config.common_settings import CommonSettings
from notification_common.scaler.scaler_settings import ScalerSettings

from app.config.settings import Settings
from tests.helm.conftest import (
    MANAGEMENT_API_ARGS,
    POLICY_HOOK_ENABLE_ARGS,
    SETTINGS_ENV_PREFIX,
    disable_policy_hook,
    setting_field_name,
)

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-consumer-service"

# Each declared setting the chart deliberately does not render, with the reason
# it is fixed. The SDD's Deployment Configuration bullet names the same set;
# keep the two in step.
NOT_CHART_SETTABLE: dict[str, str] = {
    "dead_letter_exchange_name": (
        "Becomes the x-dead-letter-exchange argument of every durable queue "
        "when it is created, and existing queues are never re-declared, so a "
        "change would split dead-letter capture between the old and the new "
        "exchange."
    ),
    "dead_letter_queue_name": (
        "Renaming the dead-letter queue would strand the dead-letters already "
        "in it, in a queue the service no longer browses."
    ),
    "dead_letter_routing_key": (
        "Becomes the x-dead-letter-routing-key argument of every durable queue "
        "when it is created, and existing queues are never re-declared, so a "
        "change would split dead-letter capture between the old and the new "
        "key."
    ),
    "routing_hash_length": (
        "Part of the routing-key encoding the Event Aggregation Service "
        "publishes with; a value that differs from the publisher's silently "
        "stops filtered delivery, and existing durable bindings keep the old "
        "encoding."
    ),
    "routing_event_type_hash_length": (
        "Part of the routing-key encoding the Event Aggregation Service "
        "publishes with; a value that differs from the publisher's silently "
        "stops filtered delivery, and existing durable bindings keep the old "
        "encoding."
    ),
    "routing_max_prefix_depth": (
        "Part of the routing-key encoding the Event Aggregation Service "
        "publishes with; a value that differs from the publisher's silently "
        "stops filtered delivery, and existing durable bindings keep the old "
        "encoding."
    ),
    "routing_max_event_type_parts": (
        "Part of the routing-key encoding the Event Aggregation Service "
        "publishes with; a value that differs from the publisher's silently "
        "stops filtered delivery, and existing durable bindings keep the old "
        "encoding."
    ),
    "grpc_keepalive_permit_without_calls": (
        "Fixed on: with it off the gRPC server answers a client that pings "
        "with no call in flight with GOAWAY ENHANCE_YOUR_CALM, so turning it "
        "off can only break clients."
    ),
    "app_env": "Read only by the test suite; nothing in the service reads it.",
    "scaler_metrics_path": (
        "Must equal the channel-pool metrics route this image serves, which "
        "the service also exempts from authentication; any other path 404s or "
        "401s every scrape and leaves the autoscaler blind."
    ),
}

OBSERVABILITY_ENDPOINT = "collector.example.com:4317"

# The renders whose union is the rendered key set. Each changes which keys
# appear: the default render takes the legacy telemetry branch and includes the
# autoscaler; the observability render takes the other branch; redis adds the
# service container's REDIS_URI; access logs on adds the access-record header
# map row; each operation list set adds its operation-filter row; the cap and
# shed overrides add their two optional rows; the
# management API switch on adds the service's management API URL row and its
# two credential rows.
SURFACE_RENDERS = {
    "default": (),
    "observability": (
        "observability.metrics.enabled=true",
        f"observability.metrics.endpoint.grpc={OBSERVABILITY_ENDPOINT}",
        "observability.tracing.enabled=true",
        f"observability.tracing.endpoint.grpc={OBSERVABILITY_ENDPOINT}",
    ),
    "redis": ("redis.enabled=true",),
    "access-logs": ("observability.logging.access.enabled=true",),
    "access-log-include": (
        "observability.logging.access.operations.include={create_durable_queue}",
    ),
    "access-log-exclude": (
        "observability.logging.access.operations.exclude={create_durable_queue}",
    ),
    "cap-and-shed-overrides": (
        "rabbitmq.max_non_durable_streams_per_pod=333",
        "rabbitmq.max_re_routable_streams_per_pod=250",
    ),
    "management-api": MANAGEMENT_API_ARGS[1::2],
}

SERVICE_POD = "service pod"
AUTOSCALER_POD = "autoscaler pod"
PERMISSIONS_YAML = "permissions YAML file"

# Which surfaces each settings class reads.
READS = {
    Settings: (SERVICE_POD, PERMISSIONS_YAML),
    AuthSettings: (SERVICE_POD,),
    ScalerSettings: (AUTOSCALER_POD,),
}

# The CommonSettings fields the autoscaler and the queue-policy hook Job read.
# Both log through notification-common's configure_logging: the autoscaler from
# run_autoscaler (notification_common/scaler/autoscaler.py:839-841), the hook
# Job from its script's main(). configure_logging takes the line format from
# common_settings.structured_logging (config/logging_config.py:122), not from
# ScalerSettings, and a JSON line's service.name from
# metadata.telemetry_service_name(), which is common_settings.service_name
# (config/metadata.py:44). READS cannot see these reads, so each must be an
# explicit env entry of both containers; without one the pod logs in the
# library's default format under the library's default name, whatever the
# operator chose for the service.
AUTOSCALER_COMMON_READS = ("structured_logging", "service_name")

HOOK_JOB_POD = "queue-policy hook Job"
COMMON_READING_PODS = (AUTOSCALER_POD, HOOK_JOB_POD)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def _render_documents(*extra_set: str) -> list[dict]:
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    # Before the caller's own overrides: helm takes the last --set.
    disable_policy_hook(args)
    for kv in extra_set:
        args.extend(["--set", kv])
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _one(docs: list[dict], kind: str, name_suffix: str) -> dict:
    matches = [
        doc
        for doc in docs
        if doc["kind"] == kind and doc["metadata"]["name"].endswith(name_suffix)
    ]
    assert len(matches) == 1, f"expected one {kind} named *{name_suffix}"
    return matches[0]


def _container_env_names(deployment: dict) -> set[str]:
    """Every env name of the workload's one container, `valueFrom` included."""
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1, f"expected one container: {containers}"
    return {entry["name"] for entry in containers[0]["env"]}


def _missing_reads(reads: tuple[str, ...], env_names: set[str]) -> list[str]:
    """The fields in ``reads`` that no name in ``env_names`` sets, sorted."""
    return sorted(set(reads) - _field_names(env_names))


@pytest.fixture(scope="module")
def common_reading_env_names() -> dict[str, set[str]]:
    """The env names of each pod in COMMON_READING_PODS. Read-only."""
    docs = _render_documents(*POLICY_HOOK_ENABLE_ARGS)
    return {
        AUTOSCALER_POD: _container_env_names(_one(docs, "Deployment", "-autoscaler")),
        HOOK_JOB_POD: _container_env_names(_one(docs, "Job", "-queue-policy")),
    }


def _field_names(env_names: set[str]) -> set[str]:
    """The setting field names a set of env var names resolves to.

    One prefix serves every class in READS, which TestEnvPrefix pins.
    """
    fields = (setting_field_name(name) for name in env_names)
    return {field for field in fields if field is not None}


def _surfaces(docs: list[dict]) -> dict[str, set[str]]:
    """The field names each surface of one render supplies."""
    deployments = [doc for doc in docs if doc["kind"] == "Deployment"]
    service = [
        d for d in deployments if not d["metadata"]["name"].endswith("-autoscaler")
    ]
    assert len(service) == 1, f"expected one service Deployment: {service}"

    settings_data = _one(docs, "ConfigMap", "-settings")["data"]
    permissions_data = _one(docs, "ConfigMap", "-granular-permissions")["data"]
    assert len(permissions_data) == 1, f"expected one file: {permissions_data}"
    permissions_file = yaml.safe_load(next(iter(permissions_data.values()))) or {}

    surfaces = {
        SERVICE_POD: _field_names(
            set(settings_data) | _container_env_names(service[0])
        ),
        AUTOSCALER_POD: set(),
        PERMISSIONS_YAML: set(permissions_file),
    }
    autoscaler = [
        d for d in deployments if d["metadata"]["name"].endswith("-autoscaler")
    ]
    if autoscaler:
        surfaces[AUTOSCALER_POD] = _field_names(_container_env_names(autoscaler[0]))
    return surfaces


def _uncovered_fields(
    declared: set[str], covered: set[str], recorded: dict[str, str]
) -> list[str]:
    """Declared fields that are neither covered nor recorded, sorted."""
    return sorted(declared - covered - set(recorded))


def _stale_entries(
    recorded: dict[str, str], declared: set[str], covered: set[str]
) -> list[str]:
    """Recorded entries that are not declared fields or are covered, sorted."""
    return sorted(name for name in recorded if name not in declared or name in covered)


@pytest.fixture(scope="module")
def rendered_surfaces() -> dict[str, set[str]]:
    """Each surface's field names, unioned over SURFACE_RENDERS. Read-only."""
    union: dict[str, set[str]] = {
        SERVICE_POD: set(),
        AUTOSCALER_POD: set(),
        PERMISSIONS_YAML: set(),
    }
    for extra_set in SURFACE_RENDERS.values():
        for surface, names in _surfaces(_render_documents(*extra_set)).items():
            union[surface] |= names
    return union


def _all_declared() -> set[str]:
    return {name for settings_cls in READS for name in settings_cls.model_fields}


class TestEveryDeclaredSettingIsCovered:
    """Each declared field is rendered where its class reads it, or recorded."""

    @pytest.mark.parametrize("settings_cls", list(READS), ids=lambda c: c.__name__)
    def test_no_field_is_left_out(self, rendered_surfaces, settings_cls):
        covered = set().union(*(rendered_surfaces[s] for s in READS[settings_cls]))

        uncovered = _uncovered_fields(
            set(settings_cls.model_fields), covered, NOT_CHART_SETTABLE
        )

        assert uncovered == [], (
            f"{settings_cls.__name__} fields with no chart value: {uncovered}. "
            "Render each one, or record it in NOT_CHART_SETTABLE with the reason "
            "it is fixed (and in the SDD's Deployment Configuration bullet)."
        )


class TestNotChartSettableIsCurrent:
    """Each recorded entry is a declared field that the chart does not render."""

    def test_no_entry_is_stale(self, rendered_surfaces):
        covered = set().union(*rendered_surfaces.values())

        stale = _stale_entries(NOT_CHART_SETTABLE, _all_declared(), covered)

        assert stale == [], (
            f"NOT_CHART_SETTABLE entries that are no longer declared or are now "
            f"rendered: {stale}. Remove them here and from the SDD's Deployment "
            "Configuration bullet."
        )

    @pytest.mark.parametrize("name", list(NOT_CHART_SETTABLE))
    def test_every_entry_states_a_reason(self, name):
        assert NOT_CHART_SETTABLE[name].strip()


class TestCommonSettingsReadsOfTheLoggingPods:
    """The autoscaler and the hook Job carry every CommonSettings field they read."""

    @pytest.mark.parametrize("pod", COMMON_READING_PODS)
    def test_every_read_is_an_env_entry(self, common_reading_env_names, pod):
        missing = _missing_reads(AUTOSCALER_COMMON_READS, common_reading_env_names[pod])

        assert missing == [], (
            f"The {pod} reads {missing} through notification-common's logging "
            "setup but its container sets no env var for them. Render an "
            "explicit env entry from the same helper as the settings "
            "ConfigMap's row."
        )

    @pytest.mark.parametrize("field", AUTOSCALER_COMMON_READS)
    def test_every_read_is_a_common_settings_field(self, field):
        assert field in CommonSettings.model_fields


class TestEnvPrefix:
    """Env names map to fields through one prefix, so the classes must share it."""

    @pytest.mark.parametrize("settings_cls", list(READS), ids=lambda c: c.__name__)
    def test_class_reads_the_shared_prefix(self, settings_cls):
        assert settings_cls.model_config["env_prefix"] == SETTINGS_ENV_PREFIX


class TestClosureChecks:
    """The two checks above fail when they should.

    Run on small inputs, because against the real chart both are expected to
    find nothing, and an empty result alone cannot show that a check works.
    """

    def test_a_field_neither_covered_nor_recorded_is_reported(self):
        assert _uncovered_fields({"a", "b", "c"}, {"a"}, {"b": "fixed"}) == ["c"]

    def test_a_recorded_name_that_is_not_declared_is_stale(self):
        assert _stale_entries({"gone": "fixed"}, {"a"}, set()) == ["gone"]

    def test_a_recorded_name_that_is_now_covered_is_stale(self):
        assert _stale_entries({"a": "fixed"}, {"a"}, {"a"}) == ["a"]

    def test_a_recorded_name_that_is_declared_and_uncovered_is_current(self):
        assert _stale_entries({"a": "fixed"}, {"a"}, set()) == []

    def test_a_read_with_no_env_entry_is_missing(self):
        env_names = {"OMNI_EVENTS_STRUCTURED_LOGGING", "OMNI_EVENTS_SCALER_LOG_LEVEL"}

        assert _missing_reads(AUTOSCALER_COMMON_READS, env_names) == ["service_name"]

    def test_a_read_with_its_env_entry_is_not_missing(self):
        env_names = {"OMNI_EVENTS_STRUCTURED_LOGGING", "OMNI_EVENTS_SERVICE_NAME"}

        assert _missing_reads(AUTOSCALER_COMMON_READS, env_names) == []
