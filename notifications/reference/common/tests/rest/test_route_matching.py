# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from fastapi import APIRouter, FastAPI

from notification_common.rest import route_matching

EVENT_TEMPLATE = "/api/v1/events/{eid}"
FLAT_TEMPLATE = "/flat/{item}"


@pytest.fixture
def app():
    """An app with a route included under a prefix and a route of its own."""
    application = FastAPI()

    router = APIRouter()
    router.get("/events/{eid}")(lambda eid: {"eid": eid})
    application.include_router(router, prefix="/api/v1")

    application.get(FLAT_TEMPLATE)(lambda item: {"item": item})
    return application


def request_scope(app, path, method="GET"):
    """Build the ASGI scope of an HTTP request to ``app``."""
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "headers": [],
        "query_string": b"",
        "app": app,
    }


class TestMatchedRoute:
    def test_prefixed_include_gives_the_full_template(self, app):
        matched = route_matching.matched_route(request_scope(app, "/api/v1/events/a"))

        assert matched.template == EVENT_TEMPLATE

    def test_carries_the_path_parameter_values(self, app):
        matched = route_matching.matched_route(request_scope(app, "/api/v1/events/a"))

        assert matched.path_params == {"eid": "a"}

    def test_carries_the_matched_route(self, app):
        matched = route_matching.matched_route(request_scope(app, "/flat/abc"))

        assert (matched.route.name, matched.route.path) == ("<lambda>", FLAT_TEMPLATE)

    @pytest.mark.parametrize(
        "path, method",
        [("/api/v1/events/a", "POST"), ("/nope", "GET")],
        ids=["other-method", "no-route"],
    )
    def test_no_full_match_is_none(self, app, path, method):
        assert route_matching.matched_route(request_scope(app, path, method)) is None

    def test_scope_without_an_app_is_none(self):
        assert route_matching.matched_route(request_scope(None, "/x")) is None

    class TestWithoutIterRouteContexts:
        """The fallback for a FastAPI that predates iter_route_contexts."""

        @pytest.fixture(autouse=True)
        def older_fastapi(self, mocker):
            mocker.patch.object(route_matching, "iter_route_contexts", None)

        def test_flat_route_carries_its_template_and_values(self, app):
            matched = route_matching.matched_route(request_scope(app, "/flat/abc"))

            assert (matched.template, matched.path_params) == (
                FLAT_TEMPLATE,
                {"item": "abc"},
            )

        def test_included_route_carries_the_full_template_and_values(self, app):
            matched = route_matching.matched_route(
                request_scope(app, "/api/v1/events/a")
            )

            assert (matched.template, matched.path_params) == (
                EVENT_TEMPLATE,
                {"eid": "a"},
            )


class TestMatchedRouteTemplate:
    def test_full_match_on_a_prefixed_include_is_the_full_template(self, app):
        scope = request_scope(app, "/api/v1/events/abc")

        assert route_matching.matched_route_template(scope) == EVENT_TEMPLATE

    def test_path_match_with_another_method_is_none(self, app):
        scope = request_scope(app, "/api/v1/events/abc", method="POST")

        assert route_matching.matched_route_template(scope) is None

    def test_no_match_is_none(self, app):
        assert (
            route_matching.matched_route_template(request_scope(app, "/nope")) is None
        )

    def test_scope_without_an_app_is_none(self):
        assert route_matching.matched_route_template(request_scope(None, "/x")) is None

    class TestWithoutIterRouteContexts:
        """The fallback for a FastAPI that predates iter_route_contexts."""

        @pytest.fixture(autouse=True)
        def older_fastapi(self, mocker):
            mocker.patch.object(route_matching, "iter_route_contexts", None)

        def test_flat_route_matches_its_own_template(self, app):
            scope = request_scope(app, "/flat/abc")

            assert route_matching.matched_route_template(scope) == FLAT_TEMPLATE

        def test_included_router_is_expanded_to_the_full_template(self, app):
            scope = request_scope(app, "/api/v1/events/abc")

            assert route_matching.matched_route_template(scope) == EVENT_TEMPLATE
