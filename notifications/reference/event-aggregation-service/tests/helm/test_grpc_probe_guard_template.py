# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helm-template pins for the Deployment's gRPC probe guard.

The chart's default liveness and readiness probes both query the gRPC health
service, which service.grpc.healthCheckingEnabled turns off. With it off a grpc
probe always fails: the readiness probe keeps the pod from becoming Ready and
the liveness probe has the kubelet restart it. So templates/deployment.yaml
refuses to render health checking off while either probe still has a grpc
handler. It reads the switch the way pydantic reads the rendered string, and it
names every such probe in one failure.

Helm merges a values override into the chart's probe maps, so a replacement
probe needs `grpc: null` beside its new handler. HTTP_HEALTH_PROBES is that
documented replacement: an httpGet on the REST health path at the container
port named `http`.
"""

import pytest

from tests.helm.conftest import (
    DEPLOYMENT_TEMPLATE,
    HTTP_HEALTH_PROBES,
    REST_HEALTH_PATH,
    REST_PORT_NAME,
    http_health_probe,
    render,
    render_error,
    render_raw,
    requires_helm,
    single_document,
)

pytestmark = requires_helm

VALUES_HEALTH_CHECKING = "service.grpc.healthCheckingEnabled"
HEALTH_CHECKING_OFF = f"{VALUES_HEALTH_CHECKING}=false"

PROBES = ["livenessProbe", "readinessProbe"]

# The part of the guard's message shared by its singular ("is set") and plural
# ("are set") forms.
GUARD_MESSAGE = f"set while {VALUES_HEALTH_CHECKING} is false"

# The opening of the message when both probes are on grpc: the guard collects
# every such probe and fails once, naming them all.
BOTH_PROBES_MESSAGE = "livenessProbe.grpc and readinessProbe.grpc are set while"

# The override the message prescribes, in its plural and singular forms.
BOTH_PROBES_OVERRIDE = (
    "replace the probes: set livenessProbe.grpc and readinessProbe.grpc to null "
    "and supply another handler for each"
)
READINESS_OVERRIDE = (
    "replace the probe: set readinessProbe.grpc to null and supply another "
    "handler, for example"
)

# The httpGet the documented replacement gives each probe.
REST_HEALTH_GET = {"path": REST_HEALTH_PATH, "port": REST_PORT_NAME}

# The spellings the service's settings read as false and as true; pydantic
# matches them case-insensitively. Go template truthiness would read any
# non-empty string as on, so the guard must read them as pydantic does.
FALSE_SPELLINGS = ["false", "0", "no", "off", "f", "n", "FALSE", "False", "No", "N"]
TRUE_SPELLINGS = ["true", "1", "yes", "on", "t", "y", "True", "YES"]


def _render_error(*extra_set: str, set_string: tuple[str, ...] = ()) -> str:
    """The stderr of a Deployment render, asserting that it failed."""
    return render_error(
        *extra_set, show_only=DEPLOYMENT_TEMPLATE, set_string=set_string
    )


def _container(*extra_set: str) -> dict:
    """The one container of a Deployment render, asserting that it succeeded."""
    output = render(*extra_set, show_only=DEPLOYMENT_TEMPLATE)
    pod_spec = single_document(output, "Deployment")["spec"]["template"]["spec"]
    containers = pod_spec["containers"]
    assert len(containers) == 1, f"expected exactly one container: {containers}"
    return containers[0]


def _without_grpc_null(values: tuple[str, ...]) -> tuple[str, ...]:
    """The given probe overrides minus their `<probe>.grpc=null` entries."""
    return tuple(v for v in values if not v.endswith(".grpc=null"))


@pytest.fixture(scope="module")
def default_probes_error() -> str:
    """The failure of health checking off with both default grpc probes."""
    return _render_error(HEALTH_CHECKING_OFF)


@pytest.fixture(scope="module")
def liveness_replaced_error() -> str:
    """The failure of health checking off with only the liveness probe replaced."""
    return _render_error(HEALTH_CHECKING_OFF, *http_health_probe("livenessProbe"))


@pytest.fixture(scope="module")
def readiness_replaced_error() -> str:
    """The failure of health checking off with only the readiness probe replaced."""
    return _render_error(HEALTH_CHECKING_OFF, *http_health_probe("readinessProbe"))


@pytest.fixture(scope="module")
def http_probes_container() -> dict:
    """The container of health checking off with both probes replaced."""
    return _container(HEALTH_CHECKING_OFF, *HTTP_HEALTH_PROBES)


class TestHealthCheckingOffWithDefaultProbes:
    """Both default probes are on grpc, so one failure names both."""

    def test_render_fails(self):
        result = render_raw(HEALTH_CHECKING_OFF, show_only=DEPLOYMENT_TEMPLATE)

        assert result.returncode != 0

    def test_failure_names_both_probes(self, default_probes_error):
        # A guard that failed on the first probe it found would name only the
        # liveness probe, and the operator would meet a second failure for the
        # readiness probe after fixing the first.
        assert BOTH_PROBES_MESSAGE in default_probes_error

    def test_failure_names_the_switch(self, default_probes_error):
        assert GUARD_MESSAGE in default_probes_error

    def test_failure_names_the_override_for_both_probes(self, default_probes_error):
        assert BOTH_PROBES_OVERRIDE in default_probes_error


class TestHealthCheckingOffWithOneProbeReplaced:
    """Only the probe still on grpc is named, in the single-probe wording."""

    def test_replacing_only_liveness_names_the_readiness_probe(
        self, liveness_replaced_error
    ):
        assert f"readinessProbe.grpc is {GUARD_MESSAGE}" in liveness_replaced_error

    def test_replacing_only_liveness_does_not_name_the_liveness_probe(
        self, liveness_replaced_error
    ):
        assert "livenessProbe" not in liveness_replaced_error

    def test_replacing_only_liveness_names_the_single_probe_override(
        self, liveness_replaced_error
    ):
        assert READINESS_OVERRIDE in liveness_replaced_error

    def test_replacing_only_readiness_names_the_liveness_probe(
        self, readiness_replaced_error
    ):
        assert f"livenessProbe.grpc is {GUARD_MESSAGE}" in readiness_replaced_error

    def test_replacing_only_readiness_does_not_name_the_readiness_probe(
        self, readiness_replaced_error
    ):
        assert "readinessProbe" not in readiness_replaced_error


class TestHealthCheckingOffWithBothProbesReplaced:
    """The documented override renders, with both grpc handlers gone."""

    def test_render_succeeds(self):
        result = render_raw(
            HEALTH_CHECKING_OFF, *HTTP_HEALTH_PROBES, show_only=DEPLOYMENT_TEMPLATE
        )

        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("probe", PROBES)
    def test_probe_has_no_grpc_handler(self, http_probes_container, probe):
        assert "grpc" not in http_probes_container[probe]

    @pytest.mark.parametrize("probe", PROBES)
    def test_probe_uses_the_rest_health_path(self, http_probes_container, probe):
        assert http_probes_container[probe]["httpGet"] == REST_HEALTH_GET

    def test_the_named_probe_port_is_a_container_port_of_the_same_render(
        self, http_probes_container
    ):
        # A probe that names a port the container does not declare never
        # connects. The deployment declares the `http` port whether or not
        # rest.enabled is on; with REST off nothing listens on it.
        probe_ports = {http_probes_container[p]["httpGet"]["port"] for p in PROBES}
        port_names = {port["name"] for port in http_probes_container["ports"]}

        assert probe_ports <= port_names

    def test_an_added_handler_without_the_null_still_fails(self):
        # Helm merges the override into the default probe map, so without the
        # null the default grpc key stays beside the httpGet.
        error = _render_error(
            HEALTH_CHECKING_OFF, *_without_grpc_null(HTTP_HEALTH_PROBES)
        )

        assert BOTH_PROBES_MESSAGE in error


class TestHealthCheckingOffWithBothProbesRemoved:
    """With no probes at all there is no grpc probe for the guard to refuse."""

    def test_render_succeeds(self):
        # --set <probe>=null removes the whole probe map.
        result = render_raw(
            HEALTH_CHECKING_OFF,
            "livenessProbe=null",
            "readinessProbe=null",
            show_only=DEPLOYMENT_TEMPLATE,
        )

        assert result.returncode == 0, result.stderr


class TestHealthCheckingOnWithDefaultProbes:
    """The guard leaves the default grpc probes alone while health checking is on."""

    def test_default_render_succeeds(self):
        result = render_raw(show_only=DEPLOYMENT_TEMPLATE)

        assert result.returncode == 0, result.stderr

    def test_default_render_keeps_the_grpc_liveness_probe(self):
        assert "grpc" in _container()["livenessProbe"]

    @pytest.mark.parametrize("spelling", TRUE_SPELLINGS)
    def test_a_string_spelling_of_true_renders(self, spelling):
        # A guard that read every string as off would refuse these.
        result = render_raw(
            show_only=DEPLOYMENT_TEMPLATE,
            set_string=(f"{VALUES_HEALTH_CHECKING}={spelling}",),
        )

        assert result.returncode == 0, result.stderr

    def test_an_unreadable_spelling_renders(self):
        # A spelling the service cannot read does not count as off here; the
        # service refuses it at startup.
        result = render_raw(
            show_only=DEPLOYMENT_TEMPLATE,
            set_string=(f"{VALUES_HEALTH_CHECKING}=maybe",),
        )

        assert result.returncode == 0, result.stderr


class TestHealthCheckingSpelledAsAString:
    """A string spelling the service reads as false trips the guard too."""

    @pytest.mark.parametrize("spelling", FALSE_SPELLINGS)
    def test_a_string_spelling_of_false_fails(self, spelling):
        error = _render_error(set_string=(f"{VALUES_HEALTH_CHECKING}={spelling}",))

        assert GUARD_MESSAGE in error
