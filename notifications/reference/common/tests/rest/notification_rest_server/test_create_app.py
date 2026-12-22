# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from fastapi.testclient import TestClient

from notification_common.auth.principal_source import PrincipalSource
from notification_common.config.metadata import version_number
from notification_common.errors.errors import ServerError
from notification_common.rest import notification_rest_server
from notification_common.rest.notification_rest_server import NotificationRestServer

_ALLOWED_ORIGIN = "https://app.example.com"


def _preflight(app, origin):
    """Send a CORS preflight for GET /probe from ``origin``."""
    return TestClient(app).options(
        "/probe",
        headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
    )


@pytest.fixture
def cors_app_factory(auth_source):
    """Build an auth-free app with a /probe route and the given CORS origins."""
    auth_source(PrincipalSource.DISABLED)

    def _build(cors_allow_origins):
        app = NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            cors_allow_origins=cors_allow_origins,
        )
        app.get("/probe")(lambda: {"ok": True})
        return app

    return _build


class TestCreateApp:
    """Tests for create_app method."""

    def test_create_app_returns_instance(self, basic_app):
        """Test that create_app returns a server instance."""
        assert isinstance(basic_app, NotificationRestServer)

    def test_create_app_sets_title(self, basic_app):
        """Test that create_app sets the title."""
        # noinspection PyUnresolvedReferences
        assert basic_app.title == "Test API"

    def test_create_app_sets_description(self, basic_app):
        """Test that create_app sets the description."""
        # noinspection PyUnresolvedReferences
        assert "Test Description" in basic_app.description

    def test_create_app_uses_version_from_metadata(self, basic_app):
        """Test that create_app uses the version from metadata."""
        # noinspection PyUnresolvedReferences
        assert basic_app.version == version_number()

    def test_create_app_stores_instance(self, basic_app):
        """Test that create_app stores the app instance."""
        assert NotificationRestServer._app_instance == basic_app

    def test_create_app_with_cors_disabled(self):
        """Test that CORS middleware is not added when disabled."""
        app = NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            cors_enabled=False,
        )

        assert isinstance(app, NotificationRestServer)

    def test_create_app_with_custom_excluded_paths(self):
        """Test that custom excluded paths can be provided."""
        app = NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            auth_excluded_paths=["/custom/health"],
            tracing_excluded_paths=["/custom/metrics"],
        )

        assert isinstance(app, NotificationRestServer)

    def test_create_app_with_custom_lifespan(self, custom_lifespan):
        """Test that custom lifespan handler can be provided."""
        app = NotificationRestServer.create_app(
            title="Test API",
            description="Test Description",
            lifespan_handler=custom_lifespan,
        )

        assert isinstance(app, NotificationRestServer)

    def test_create_app_uses_default_lifespan_when_none_provided(self, basic_app):
        """Test that default lifespan is used when none provided."""
        assert basic_app.router.lifespan_context is not None

    def test_no_origins_sends_no_allow_origin_header(self, cors_app_factory):
        response = _preflight(cors_app_factory([]), _ALLOWED_ORIGIN)

        assert "access-control-allow-origin" not in response.headers

    def test_configured_origin_is_echoed(self, cors_app_factory):
        response = _preflight(cors_app_factory([_ALLOWED_ORIGIN]), _ALLOWED_ORIGIN)

        assert response.headers["access-control-allow-origin"] == _ALLOWED_ORIGIN

    def test_configured_origin_allows_credentials(self, cors_app_factory):
        response = _preflight(cors_app_factory([_ALLOWED_ORIGIN]), _ALLOWED_ORIGIN)

        assert response.headers["access-control-allow-credentials"] == "true"

    def test_unlisted_origin_is_not_echoed(self, cors_app_factory):
        response = _preflight(
            cors_app_factory([_ALLOWED_ORIGIN]), "https://evil.example.com"
        )

        assert "access-control-allow-origin" not in response.headers

    def test_defaults_to_the_configured_setting(self, mocker, cors_app_factory):
        mocker.patch.object(
            notification_rest_server.common_settings,
            "cors_allow_origins",
            [_ALLOWED_ORIGIN],
        )

        response = _preflight(cors_app_factory(None), _ALLOWED_ORIGIN)

        assert response.headers["access-control-allow-origin"] == _ALLOWED_ORIGIN

    def test_wildcard_origin_with_credentials_fails_at_startup(self, cors_app_factory):
        with pytest.raises(ServerError, match="must not contain '\\*'"):
            cors_app_factory(["https://app.example.com", "*"])

    def test_wildcard_from_settings_fails_at_startup(self, mocker, cors_app_factory):
        mocker.patch.object(
            notification_rest_server.common_settings, "cors_allow_origins", ["*"]
        )

        with pytest.raises(ServerError, match="must not contain"):
            cors_app_factory(None)

    def test_null_origin_fails_at_startup(self, cors_app_factory):
        with pytest.raises(ServerError, match="must not contain 'null'"):
            cors_app_factory(["null"])

    def test_origin_with_a_path_fails_at_startup(self, cors_app_factory):
        with pytest.raises(ServerError, match="is not written the way browsers send"):
            cors_app_factory(["https://app.example.com/"])

    def test_argument_origins_are_normalized(self, cors_app_factory):
        app = cors_app_factory([" HTTPS://App.Example.com ", ""])

        response = _preflight(app, _ALLOWED_ORIGIN)

        assert response.headers["access-control-allow-origin"] == _ALLOWED_ORIGIN
