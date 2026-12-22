# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""If the chart renders, the service's settings load.

The settings ConfigMap's auth helpers fail the render for every auth and
permissions configuration the service's settings validators refuse, so such
a mistake surfaces at `helm template` / `helm upgrade` rather than as a
crash-looping pod. The exact form of each CORS origin is the exception: only
the service checks it, at startup.

This module checks that promise from the other side: it renders the ConfigMap
for valid value combinations and loads the rendered OMNI_EVENTS_* data into
the settings models the service constructs at startup, with every other
OMNI_EVENTS_* variable removed from the environment.

The log level helper makes the same promise: it fails the render for a value
outside the five names that both Python logging and uvicorn accept, and maps
the Python aliases that uvicorn refuses. The log level tests render each level
a chart user may set and check that the loaded level is one both consumers
accept.
"""

import json
import logging

import pytest
import uvicorn.config
from notification_common.config import auth_settings

from app.config.settings import Settings
from tests.helm.conftest import apply_rendered_data, requires_helm

pytestmark = requires_helm

OPENID = (
    "openId.openIdConfigurationUri=https://idp.example.com/.well-known/openid-configuration",
    "openId.clientRegistrations[0].name=default",
    "openId.clientRegistrations[0].clientId=default-client",
)

VALID_COMBINATIONS = {
    "chart-defaults": (),
    "deployment-openid": (
        "httpProxy.enabled=true",
        "httpProxy.authExtension.enabled=true",
        "openId.enabled=true",
        *OPENID,
        "openId.principalIdClaim=oid",
        "permissions.enabled=true",
    ),
    "with-cors-origins": (
        "rest.corsAllowOrigins={https://a.example.com,https://b.example.com}",
    ),
    "explicit-jwt": ("principalSource=jwt", *OPENID),
    "jwt-additional-audience-only": (
        "principalSource=jwt",
        "openId.openIdConfigurationUri=https://idp.example.com/x",
        "openId.additionalJwtAudience[0]=extra",
    ),
    "opaque": ("principalSource=opaque", "openId.openIdConfigurationUri=https://x"),
    "user-info-service": ("principalSource=userInfoService",),
    "disabled": ("principalSource=disabled",),
}


# The log level inputs a chart user may set, keyed by test id: the default,
# each canonical name in lower case, and the Python aliases.
LOG_LEVEL_INPUTS = {
    "default": (),
    **{
        value: (f"observability.logging.level={value}",)
        for value in (
            *("debug", "info", "warning", "error", "critical"),
            *("warn", "fatal", "notset"),
        )
    },
}


@pytest.fixture
def rendered_data(request, monkeypatch) -> dict:
    """The environment rendered from one of VALID_COMBINATIONS."""
    return apply_rendered_data(monkeypatch, *VALID_COMBINATIONS[request.param])


@pytest.fixture
def rendered_log_level_data(request, monkeypatch) -> dict:
    """The environment rendered from one of LOG_LEVEL_INPUTS."""
    return apply_rendered_data(monkeypatch, *LOG_LEVEL_INPUTS[request.param])


@pytest.mark.parametrize("rendered_data", VALID_COMBINATIONS, indirect=True)
class TestRenderedSettingsLoad:
    def test_settings_load_the_rendered_cors_origins(self, rendered_data):
        settings = Settings()

        expected = json.loads(rendered_data["OMNI_EVENTS_CORS_ALLOW_ORIGINS"])
        assert settings.cors_allow_origins == expected

    def test_auth_settings_load_the_rendered_principal_source(
        self, rendered_data, mocker
    ):
        # AuthSettings reads permissions_enabled from the module's
        # common_settings singleton rather than from the environment, so it is
        # handed the settings loaded from the same rendered data.
        mocker.patch.object(auth_settings, "common_settings", Settings())

        loaded = auth_settings.AuthSettings()

        expected = rendered_data["OMNI_EVENTS_PRINCIPAL_SOURCE"]
        assert loaded.principal_source.value == expected


@pytest.mark.parametrize("rendered_log_level_data", LOG_LEVEL_INPUTS, indirect=True)
class TestRenderedLogLevelIsAccepted:
    """Both consumers of the rendered log level accept it.

    These check membership in each consumer's own table rather than calling
    the consumer: logging.basicConfig skips setLevel when the root logger
    already has a handler, as it does under pytest's log capture, and
    constructing uvicorn.Config registers TRACE process-wide.
    """

    def test_python_logging_accepts_the_level(self, rendered_log_level_data):
        # configure_logging() hands the level to logging.basicConfig at every
        # start; this membership is the check logging makes on a level name.
        settings = Settings()

        assert settings.log_level in logging.getLevelNamesMapping()

    def test_uvicorn_accepts_the_level(self, rendered_log_level_data):
        # The REST server, on by default, passes the lower-cased level to
        # uvicorn.Config, which looks it up in LOG_LEVELS.
        settings = Settings()

        assert settings.log_level.lower() in uvicorn.config.LOG_LEVELS
