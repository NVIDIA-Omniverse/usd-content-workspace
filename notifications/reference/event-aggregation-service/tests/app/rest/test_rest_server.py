# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for REST server."""

import importlib
import runpy
from collections import Counter
from pathlib import Path

import pytest
import yaml
from fastapi.middleware.cors import CORSMiddleware
from notification_common.rest.notification_rest_server import NotificationRestServer

from app.lib.observability.access_log_hooks import ACCESS_LOG_HOOKS
from app.rest.rest_server import rest_server, RestServer

# The two operations that carry a request body, and so the body-size cap.
PUBLISH_PATHS = ["/api/v1beta/events", "/api/v1beta/events/batch"]

# The committed OpenAPI document, which `uv run generate_openapi_yaml` writes.
OPENAPI_YAML = Path(__file__).resolve().parents[3] / "openapi.yaml"

# The keys of an OpenAPI path item that name an operation; its other keys, such
# as "parameters" and "summary", do not.
OPERATION_METHODS = {
    "get",
    "put",
    "post",
    "delete",
    "options",
    "head",
    "patch",
    "trace",
}


def _operation_ids(schema: dict) -> dict[tuple[str, str], str | None]:
    """The operationId of each operation in the document, keyed by path and
    method; None for an operation that declares none."""
    return {
        (path, method): operation.get("operationId")
        for path, item in schema["paths"].items()
        for method, operation in item.items()
        if method in OPERATION_METHODS
    }


class TestPublishResponseDocumentation:
    """The publish operations document the cap, and no longer document 503 or 429.

    The 503 came from a channel-pool-exhaustion branch the publisher can no
    longer reach: it reports a broker failure as a 200 carrying success=false
    and a failure_reason. The 429 claimed a rate limit that neither the service
    nor the shared library implements. Advertising a status the service never
    returns misleads a client into coding a retry for it, so the absence of
    both is pinned alongside the presence of the 413 the cap does return.
    """

    @pytest.fixture
    def responses(self):
        """Return the documented responses of each publish operation."""
        paths = rest_server.openapi()["paths"]
        return {path: paths[path]["post"]["responses"] for path in PUBLISH_PATHS}

    @pytest.mark.parametrize("path", PUBLISH_PATHS)
    def test_documents_the_oversize_body_refusal(self, responses, path):
        assert "413" in responses[path]

    @pytest.mark.parametrize("path", PUBLISH_PATHS)
    def test_no_longer_documents_the_unreachable_503(self, responses, path):
        assert "503" not in responses[path]

    @pytest.mark.parametrize("path", PUBLISH_PATHS)
    def test_does_not_document_the_unimplemented_429(self, responses, path):
        assert "429" not in responses[path]


class TestRestServer:
    """Tests for RestServer class."""

    def test_rest_server_extends_notification_rest_server(self):
        """Test that RestServer extends NotificationRestServer."""
        assert issubclass(RestServer, NotificationRestServer)

    def test_rest_server_is_instance_of_rest_server_class(self):
        """Test that rest_server is an instance of RestServer."""
        assert isinstance(rest_server, RestServer)

    def test_rest_server_has_title(self):
        """Test that rest_server has a title."""
        assert rest_server.title == "Event Publishing API"

    def test_rest_server_has_version_from_metadata(self):
        """Test that rest_server version comes from metadata."""
        # Version is dynamically loaded from pyproject.toml
        assert rest_server.version is not None
        assert len(rest_server.version) > 0

    def test_rest_server_has_routes(self):
        """Test that rest_server has routes registered."""
        # Routers are attached via include_router, which FastAPI stores as
        # _IncludedRouter entries in app.routes rather than flattened Route
        # objects, so assert against the OpenAPI path set (the routing surface
        # clients actually see).
        paths = rest_server.openapi().get("paths", {})
        assert "/api/v1beta/events" in paths
        assert "/api/v1beta/events/batch" in paths
        assert "/api/v1beta/health" in paths

    @pytest.mark.asyncio
    async def test_start_server_method_exists(self):
        """Test that start_server method exists."""
        assert hasattr(RestServer, "start_server")
        assert callable(RestServer.start_server)

    def test_custom_openapi_function_exists(self):
        """Test that custom_openapi function exists."""
        assert hasattr(rest_server, "openapi")
        assert callable(rest_server.openapi)


class TestAccessLogHooks:
    def test_returns_the_hooks_the_grpc_server_returns(self):
        # One object for both transports, so the two name and extract alike.
        assert RestServer.access_log_hooks() is ACCESS_LOG_HOOKS


def _cors_origins(app) -> list[list[str]]:
    """The allow_origins of each CORS middleware on the app."""
    return [
        m.kwargs["allow_origins"]
        for m in app.user_middleware
        if m.cls is CORSMiddleware
    ]


class TestCreateApp:
    """The module's `create_app` call takes its CORS origins from the settings."""

    def test_default_settings_add_no_cors_middleware(self):
        assert _cors_origins(rest_server) == []

    @pytest.mark.filterwarnings("ignore:'app.rest.rest_server' found in sys.modules")
    def test_configured_origins_reach_the_cors_middleware(self, mocker):
        # Patch the settings object the module will import now: a test that
        # reloads app.config.settings replaces the module's `settings`, so the
        # object imported at the top of this file may no longer be it.
        current = importlib.import_module("app.config.settings").settings
        mocker.patch.object(current, "cors_allow_origins", ["https://a.example.com"])

        # Execute the module afresh without replacing the imported one, so the
        # RestServer class other tests hold stays the same object.
        app = runpy.run_module("app.rest.rest_server")["rest_server"]

        assert _cors_origins(app) == [["https://a.example.com"]]


class TestCustomOpenapi:
    """Tests for the custom_openapi function."""

    def test_openapi_schema_has_no_nspect_extension(self):
        """Test that the OpenAPI document carries no nSpect extension."""
        schema = rest_server.openapi()
        assert "x-nspect" not in schema["info"]

    def test_openapi_schema_has_no_nspect_tag(self):
        """Test that the nSpect ID is no longer published as a tag."""
        schema = rest_server.openapi()
        assert "nspect_id" not in [tag["name"] for tag in schema.get("tags", [])]

    def test_openapi_schema_has_security_schemes(self):
        """Test that the OpenAPI schema includes security schemes."""
        schema = rest_server.openapi()
        assert "components" in schema
        assert "securitySchemes" in schema["components"]

    def test_openapi_schema_has_governance_compliant_validation_error(self):
        """Test that the OpenAPI schema has governance-compliant errors."""
        schema = rest_server.openapi()
        assert "components" in schema
        assert "schemas" in schema["components"]
        assert "ValidationError" in schema["components"]["schemas"]
        validation_error = schema["components"]["schemas"]["ValidationError"]
        assert "properties" in validation_error
        assert "loc" in validation_error["properties"]
        assert "maxItems" in validation_error["properties"]["loc"]

    def test_openapi_schema_declares_the_apache_licence(self):
        """Test that info.license declares Apache-2.0."""
        schema = rest_server.openapi()
        assert schema["info"]["license"] == {
            "name": "Apache-2.0",
            "url": "https://www.apache.org/licenses/LICENSE-2.0",
        }


class TestOperationIds:
    """Each operation in the document declares a stable, version-free operationId.

    A business route's operationId is the operation name its access records
    report (pinned against the records in test_access_log_hooks.py), so a
    client generated from the document and an operator reading the records
    name the operation alike. The health route's is declared too, so no
    operationId is FastAPI's generated default, which carries the path and so
    the API version.
    """

    def test_declares_exactly_the_pinned_operation_ids(self):
        # A route added without a declared operationId fails here too: its
        # generated default is not in this table.
        assert _operation_ids(rest_server.openapi()) == {
            ("/api/v1beta/events", "post"): "publish_event",
            ("/api/v1beta/events/batch", "post"): "batch_publish_events",
            ("/api/v1beta/health", "get"): "health_check",
        }

    def test_no_operation_id_repeats(self):
        """Mirrors the API governance rule operation-operationId-unique.

        FastAPI's generated defaults carry the path, so they never repeat, and
        this row would pass without the declared ids too. It guards the
        declared ones, which would repeat if the router were mounted under a
        second prefix.
        """
        ids = Counter(_operation_ids(rest_server.openapi()).values())
        assert [operation_id for operation_id, n in ids.items() if n > 1] == []


class TestCommittedOpenapiDocument:
    """The committed openapi.yaml is the document the service generates."""

    def test_matches_the_generated_document(self):
        # A change to the routes or the schema without a run of
        # `uv run generate_openapi_yaml` fails here.
        committed = yaml.safe_load(OPENAPI_YAML.read_text(encoding="utf-8"))
        assert committed == rest_server.openapi()
