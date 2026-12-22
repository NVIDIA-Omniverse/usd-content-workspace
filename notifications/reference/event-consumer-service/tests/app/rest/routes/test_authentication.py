# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Which REST routes authenticate, and that capacity admission comes before
authentication on every gated route.
"""

import pytest

from notification_common.errors.errors import AuthenticationError
from tests.app.rest.routes.rest_calls import (
    DURABLE_ROUTE_REQUESTS,
    HEALTH_PATH,
    METRICS_PATH,
    NON_DURABLE_STREAM_PATH,
    request_create_durable_queue,
    request_non_durable_stream,
)

# Every route that requires a valid bearer token: the four durable routes
# plus the non-durable stream. Health and the autoscaler metrics feed are
# deliberately absent -- they are in ``AUTH_EXCLUDED_PATHS``.
AUTHENTICATED_ROUTE_REQUESTS = {
    **DURABLE_ROUTE_REQUESTS,
    "stream_non_durable": request_non_durable_stream,
}


class TestAuthenticatedRoutes:
    """
    Every authenticated route validates the caller's token before serving.

    The REST auth middleware resolves the bearer token before the request
    reaches a route, so a token that does not resolve is already refused by
    the time these run. Each route declares the check anyway, as the one
    that would still refuse a request if a real route ever landed in
    ``AUTH_EXCLUDED_PATHS``.
    """

    @pytest.mark.parametrize(
        "make_request",
        AUTHENTICATED_ROUTE_REQUESTS.values(),
        ids=list(AUTHENTICATED_ROUTE_REQUESTS),
    )
    def test_route_runs_the_authentication_dependency(
        self, client, make_request, override_authenticate, stub_gated_route_bodies
    ):
        calls = override_authenticate()

        make_request(client)

        assert len(calls) == 1

    @pytest.mark.parametrize(
        "make_request",
        AUTHENTICATED_ROUTE_REQUESTS.values(),
        ids=list(AUTHENTICATED_ROUTE_REQUESTS),
    )
    def test_rejected_token_returns_401(
        self, client, make_request, override_authenticate, stub_gated_route_bodies
    ):
        override_authenticate(side_effect=AuthenticationError("Token expired"))

        assert make_request(client).status_code == 401

    def test_rejected_token_reports_the_authentication_failure(
        self, client, override_authenticate, stub_gated_route_bodies
    ):
        # The same ``{"detail": <user_message>}`` body the shared error
        # middleware renders for every other client-facing error.
        override_authenticate(side_effect=AuthenticationError("Token expired"))

        response = request_create_durable_queue(client)

        assert response.json()["detail"] == "Token expired"

    def test_health_does_not_authenticate(self, client, override_authenticate):
        # Health is polled by the kubelet, which carries no token.
        calls = override_authenticate()

        client.get(HEALTH_PATH)

        assert calls == []

    def test_metrics_does_not_authenticate(
        self, client, override_authenticate, patch_pool_stats, make_pool_stats_by_pool
    ):
        # The autoscaler feed is scraped in-cluster and carries no token.
        calls = override_authenticate()
        patch_pool_stats(make_pool_stats_by_pool())

        client.get(METRICS_PATH)

        assert calls == []


#: The generated API documentation, and the static OAuth callback shim the
#: Swagger page uses. Both are in ``AUTH_EXCLUDED_PATHS``; neither is a route
#: this service declares, so neither carries the ``authenticate`` dependency
#: and the exclusion list is the only thing that decides whether they serve.
GENERATED_DOCS_PATHS = {
    "swagger": "/docs",
    "swagger_oauth2_redirect": "/docs/oauth2-redirect",
    "openapi": "/openapi.json",
    "redoc": "/redoc",
}


class TestGeneratedDocsPathsServeWithoutAToken:
    """
    The four generated documentation paths answer an unauthenticated GET.

    These are gated by the REST auth middleware alone, which refuses any
    path outside ``AUTH_EXCLUDED_PATHS`` before a route is ever reached. The
    list is passed explicitly to ``create_app``, so this service inherits
    none of the library's defaults and a path missing from it 401s -- which
    is what ``/redoc`` and ``/docs/oauth2-redirect`` did. Browsers reach all
    four with no Authorization header, and none of them exposes anything
    ``/docs`` and ``/openapi.json`` do not already expose unauthenticated:
    ``/redoc`` renders the same document ``/openapi.json`` serves, and
    ``/docs/oauth2-redirect`` is the static OAuth callback shim ``/docs``
    uses.
    """

    @pytest.mark.parametrize(
        "path", GENERATED_DOCS_PATHS.values(), ids=list(GENERATED_DOCS_PATHS)
    )
    def test_serves_without_an_authorization_header(self, client, path):
        assert client.get(path).status_code == 200

    def test_an_authenticated_route_still_refuses_a_tokenless_request(self, client):
        # The control for the four above: the middleware is genuinely
        # refusing tokenless requests, so those 200s are attributable to the
        # exclusion list rather than to authentication being off.
        assert client.get(NON_DURABLE_STREAM_PATH).status_code == 401


class TestNonDurableStreamAdmissionPrecedesAuthentication:
    """
    Capacity is checked before the token, matching the gRPC surface.

    ``Depends(authenticate)`` is declared after
    ``Depends(check_non_durable_capacity)``, and FastAPI resolves a
    route's dependencies in declaration order, so a saturated pod answers a
    caller whose token resolves with the capacity status that caller
    retries on rather than a 401 it would not.

    The ordering is about the answer, not about the cost: the auth
    middleware has already resolved the token by the time any dependency
    runs, so a refused stream has paid for that resolution either way, and
    a caller whose token does NOT resolve is refused 401 above the route
    entirely.
    """

    def test_a_refused_stream_never_reaches_authentication(
        self, client, capacity_guard_rejections, override_authenticate
    ):
        calls = override_authenticate()
        capacity_guard_rejections(non_durable_rejects=True)

        assert request_non_durable_stream(client).status_code == 503
        assert calls == []

    def test_an_admitted_stream_still_authenticates(
        self,
        client,
        capacity_guard_rejections,
        override_authenticate,
        stub_gated_route_bodies,
    ):
        calls = override_authenticate()
        capacity_guard_rejections()

        assert request_non_durable_stream(client).status_code == 200
        assert len(calls) == 1


class TestAdmissionPrecedesAuthenticationOnEveryDurableRoute:
    """
    The same ordering on the four durable routes, which gate on
    ``check_durable_capacity`` rather than the non-durable check above.

    FastAPI resolves a route's dependencies in declaration order, and each
    of these declares ``Depends(check_durable_capacity)`` ahead of
    ``Depends(authenticate)``. Reordering them is a one-line edit that
    changes nothing visible in a passing test suite -- both orderings still
    return an error -- but it turns a saturated pod's answer from the 503 a
    client backs off on into a 401 it would treat as a credential problem
    and not retry.
    """

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_a_refused_request_never_reaches_authentication(
        self, client, make_request, capacity_guard_rejections, override_authenticate
    ):
        calls = override_authenticate()
        capacity_guard_rejections(durable_rejects=True)

        make_request(client)

        assert calls == []

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_a_refused_request_answers_with_the_capacity_status(
        self, client, make_request, capacity_guard_rejections, override_authenticate
    ):
        override_authenticate()
        capacity_guard_rejections(durable_rejects=True)

        assert make_request(client).status_code == 503

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_a_rejected_token_is_still_reported_when_capacity_admits(
        self, client, make_request, capacity_guard_rejections, override_authenticate
    ):
        # The other half of the ordering: admission passing must not let
        # the route skip the token check.
        override_authenticate(side_effect=AuthenticationError("Token expired"))
        capacity_guard_rejections()

        assert make_request(client).status_code == 401

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_a_refused_request_does_no_broker_work(
        self,
        client,
        make_request,
        capacity_guard_rejections,
        override_authenticate,
        stub_gated_route_bodies,
    ):
        override_authenticate()
        capacity_guard_rejections(durable_rejects=True)

        make_request(client)

        for stub in stub_gated_route_bodies.values():
            stub.assert_not_called()
