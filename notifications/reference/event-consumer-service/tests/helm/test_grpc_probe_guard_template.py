# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helm-template pins for the guard on gRPC probes with health checking off.

Both default probes are grpc probes against the gRPC health service, and
service.grpc.healthCheckingEnabled turns that service off. With it off every
grpc probe fails: a grpc readinessProbe keeps the pod from ever becoming Ready
and a grpc livenessProbe has the kubelet restart it over and over. So
deployment.yaml refuses to render health checking off while either probe still
has a grpc handler, and names every such probe in one failure.

Helm merges a values override into the default probe map, so a replacement
probe needs `grpc: null` alongside its new handler; without the null the
default grpc key stays and the guard still fires. HTTP_HEALTH_PROBES is that
documented replacement: an httpGet on the REST health path at the named
container port `http`.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.helm.conftest import HTTP_HEALTH_PROBES, disable_policy_hook

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-consumer-service"

DEPLOYMENT_TEMPLATE = "templates/deployment.yaml"

VALUES_HEALTH_CHECKING = "service.grpc.healthCheckingEnabled"
HEALTH_CHECKING_OFF = f"{VALUES_HEALTH_CHECKING}=false"

# The containerPort name deployment.yaml gives service.rest.port, which the
# documented override's httpGet probes target.
REST_PORT_NAME = "http"

# The replacement of one probe only, taken from the documented pair.
LIVENESS_ONLY_REPLACED = tuple(
    p for p in HTTP_HEALTH_PROBES if p.startswith("liveness")
)
READINESS_ONLY_REPLACED = tuple(
    p for p in HTTP_HEALTH_PROBES if p.startswith("readiness")
)

# The spellings pydantic reads as false and as true, in any case. The guard
# reads the switch the way pydantic reads the rendered string (the chart's
# pydanticBool helper), so a quoted "false" counts as off where Go template
# truthiness would read any non-empty string as on.
FALSE_SPELLINGS = ["false", "0", "no", "off", "f", "n", "FALSE", "False", "No", "N"]
TRUE_SPELLINGS = ["true", "1", "yes", "on", "t", "y", "True", "YES"]

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def _render_result(
    *extra_set: str, set_string: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    """Render deployment.yaml, unchecked."""
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    args.extend(["--show-only", DEPLOYMENT_TEMPLATE])
    # Before the caller's own overrides: helm takes the last --set.
    disable_policy_hook(args)
    for kv in extra_set:
        args.extend(["--set", kv])
    for kv in set_string:
        args.extend(["--set-string", kv])
    return subprocess.run(args, capture_output=True, text=True)


def _render_error(*extra_set: str, set_string: tuple[str, ...] = ()) -> str:
    result = _render_result(*extra_set, set_string=set_string)
    assert result.returncode != 0, f"expected the render to fail:\n{result.stdout}"
    return result.stderr


def _container(*extra_set: str) -> dict:
    result = _render_result(*extra_set)
    assert result.returncode == 0, f"helm template failed:\n{result.stderr}"
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    assert len(docs) == 1, f"expected one document:\n{result.stdout}"
    return docs[0]["spec"]["template"]["spec"]["containers"][0]


@pytest.fixture(scope="module")
def both_probes_on_grpc_error() -> str:
    """The failure of health checking off with both default grpc probes."""
    return _render_error(HEALTH_CHECKING_OFF)


@pytest.fixture(scope="module")
def http_probes_container() -> dict:
    """The container of health checking off with both probes replaced."""
    return _container(HEALTH_CHECKING_OFF, *HTTP_HEALTH_PROBES)


class TestHealthCheckingOffWithDefaultProbes:
    """Both default probes are on grpc, so one failure names both."""

    def test_failure_names_both_probes(self, both_probes_on_grpc_error):
        assert "livenessProbe.grpc and readinessProbe.grpc are set while" in (
            both_probes_on_grpc_error
        )

    def test_failure_names_the_switch(self, both_probes_on_grpc_error):
        assert f"set while {VALUES_HEALTH_CHECKING} is false" in (
            both_probes_on_grpc_error
        )

    def test_failure_names_the_override_for_both_probes(
        self, both_probes_on_grpc_error
    ):
        assert (
            "set livenessProbe.grpc and readinessProbe.grpc to null and supply "
            "another handler for each" in both_probes_on_grpc_error
        )


class TestHealthCheckingOffWithOneProbeReplaced:
    """Only the probe still on grpc is named, in the single-probe wording."""

    def test_replacing_only_liveness_names_the_readiness_probe(self):
        error = _render_error(HEALTH_CHECKING_OFF, *LIVENESS_ONLY_REPLACED)

        assert (
            f"readinessProbe.grpc is set while {VALUES_HEALTH_CHECKING} is false"
            in error
        )

    def test_replacing_only_liveness_does_not_name_the_liveness_probe(self):
        error = _render_error(HEALTH_CHECKING_OFF, *LIVENESS_ONLY_REPLACED)

        assert "livenessProbe" not in error

    def test_replacing_only_liveness_names_the_single_probe_override(self):
        error = _render_error(HEALTH_CHECKING_OFF, *LIVENESS_ONLY_REPLACED)

        assert (
            "replace the probe: set readinessProbe.grpc to null and supply another "
            "handler, for example" in error
        )

    def test_replacing_only_readiness_names_the_liveness_probe(self):
        error = _render_error(HEALTH_CHECKING_OFF, *READINESS_ONLY_REPLACED)

        assert (
            f"livenessProbe.grpc is set while {VALUES_HEALTH_CHECKING} is false"
            in error
        )

    def test_replacing_only_readiness_does_not_name_the_readiness_probe(self):
        error = _render_error(HEALTH_CHECKING_OFF, *READINESS_ONLY_REPLACED)

        assert "readinessProbe" not in error


class TestHealthCheckingOffWithBothProbesReplaced:
    """The documented override renders, with the grpc handlers gone."""

    def test_liveness_probe_has_no_grpc_handler(self, http_probes_container):
        assert "grpc" not in http_probes_container["livenessProbe"]

    def test_readiness_probe_has_no_grpc_handler(self, http_probes_container):
        assert "grpc" not in http_probes_container["readinessProbe"]

    def test_liveness_probe_uses_the_rest_health_path(self, http_probes_container):
        assert http_probes_container["livenessProbe"]["httpGet"] == {
            "path": "/api/v1/health",
            "port": REST_PORT_NAME,
        }

    def test_readiness_probe_uses_the_rest_health_path(self, http_probes_container):
        assert http_probes_container["readinessProbe"]["httpGet"] == {
            "path": "/api/v1/health",
            "port": REST_PORT_NAME,
        }

    def test_the_named_probe_port_is_a_container_port_of_the_same_render(
        self, http_probes_container
    ):
        # A probe naming a port the container does not declare never connects.
        # The `http` port exists only while service.rest.enabled, which is on
        # by default.
        probe_ports = {
            http_probes_container[probe]["httpGet"]["port"]
            for probe in ("livenessProbe", "readinessProbe")
        }
        port_names = {port["name"] for port in http_probes_container["ports"]}

        assert probe_ports == {REST_PORT_NAME} and REST_PORT_NAME in port_names

    def test_an_added_handler_without_the_null_still_fails(self):
        # The merge keeps the default grpc key, which is why the documented
        # override carries the null.
        error = _render_error(
            HEALTH_CHECKING_OFF,
            *(p for p in HTTP_HEALTH_PROBES if not p.endswith(".grpc=null")),
        )

        assert "livenessProbe.grpc and readinessProbe.grpc are set while" in error


class TestHealthCheckingOffWithBothProbesRemoved:
    """With no probes at all there is no grpc probe for the guard to refuse."""

    def test_render_succeeds(self):
        result = _render_result(
            HEALTH_CHECKING_OFF, "livenessProbe=null", "readinessProbe=null"
        )

        assert result.returncode == 0, result.stderr


class TestHealthCheckingOnWithDefaultProbes:
    """The guard leaves the default grpc probes alone while health checking is on."""

    def test_default_render_keeps_the_grpc_liveness_probe(self):
        assert "grpc" in _container()["livenessProbe"]

    @pytest.mark.parametrize("spelling", TRUE_SPELLINGS)
    def test_a_string_spelling_of_true_renders(self, spelling):
        result = _render_result(set_string=(f"{VALUES_HEALTH_CHECKING}={spelling}",))

        assert result.returncode == 0, result.stderr

    def test_an_unreadable_spelling_renders(self):
        # A spelling the service cannot read does not count as off here; the
        # service refuses it at startup.
        result = _render_result(set_string=(f"{VALUES_HEALTH_CHECKING}=maybe",))

        assert result.returncode == 0, result.stderr


class TestHealthCheckingSpelledAsAString:
    """A string spelling pydantic reads as false trips the guard too."""

    @pytest.mark.parametrize("spelling", FALSE_SPELLINGS)
    def test_a_string_spelling_of_false_fails(self, spelling):
        error = _render_error(set_string=(f"{VALUES_HEALTH_CHECKING}={spelling}",))

        assert f"set while {VALUES_HEALTH_CHECKING} is false" in error
