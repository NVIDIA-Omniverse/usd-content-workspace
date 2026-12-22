# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The proxy stamp, load-balancer steering and backend protocol of the routes."""

import shutil

import pytest

from tests.helm.http_proxy_streaming_template.proxy_routes import (
    ALL_ROUTES,
    CATCH_ALL_PREFIX,
    CONTOUR_DEFAULT_STRATEGY,
    GRPC_PROXY,
    GRPC_STREAMING_ROUTES,
    H2C_PROTOCOL,
    NON_STREAMING_ROUTES,
    PROTOCOL_KEY,
    PROXY_STAMP_HEADER,
    PROXY_STAMP_VALUE,
    REST_PROXY,
    REST_ROUTES,
    ROUND_ROBIN,
    ROUTE_ORDER,
    STAMPED_ROUTE,
    STREAMING_ROUTES,
    UNSTAMPED_ROUTES,
    WEIGHTED_LEAST_REQUEST,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


class TestProxyStampRetention:
    """The X-Via-Proxy stamp on the gRPC non-durable route is permanent.

    Under SDD SR-3.7 this stamp is the admission CLASS MARKER, not a
    debugging convenience: a stamped gRPC stream arrived through Contour,
    so it is re-routable and is shed at the shed threshold, while an
    unstamped one is pinned to its pod and is refused only at the hard
    memory cap. The chart is the only thing that sets it -- Envoy's `set`
    semantics also overwrite it on every proxied request, so an external
    client cannot spoof its way into the re-routable class.

    This is NOT a rolling-upgrade transition artifact. Issue b.jfs
    ("Remove the dead chart-side X-Via-Proxy header injection..."), which
    proposed deleting the injection once _get_peer_id went away, is
    CLOSED as done/superseded precisely because SR-3.7 gave the stamp a
    permanent job. So this pin is permanent too: if a future cleanup
    deletes the `event-consumer-service.proxy-request-headers` template in
    _helpers.tpl or drops its include from http-proxy.yaml, these tests
    must fail, and the correct response is to RESTORE the injection --
    not to delete this test.

    The stamp must also stay on the gRPC ConsumeNonDurableEvents route
    ONLY. SR-3.7's recorded decision classifies REST/SSE streams as
    unconditionally re-routable in the service itself, so stamping a REST
    route would be redundant and would contradict the spec; that
    one-route-only scope is the cross-Task contract Task 2's `_is_proxied`
    is written against.
    """

    def test_non_durable_grpc_route_sets_a_request_headers_policy(self, default_routes):
        proxy, prefix = STAMPED_ROUTE

        assert "requestHeadersPolicy" in default_routes[proxy][prefix]

    def test_non_durable_grpc_route_stamps_exactly_the_proxy_header(
        self, default_routes
    ):
        proxy, prefix = STAMPED_ROUTE
        policy = default_routes[proxy][prefix]["requestHeadersPolicy"]

        assert policy["set"] == [
            {"name": PROXY_STAMP_HEADER, "value": PROXY_STAMP_VALUE}
        ]

    @pytest.mark.parametrize("proxy, prefix", UNSTAMPED_ROUTES)
    def test_no_other_route_sets_a_request_headers_policy(
        self, default_routes, proxy, prefix
    ):
        assert "requestHeadersPolicy" not in default_routes[proxy][prefix]

    def test_exactly_one_route_across_both_proxies_carries_the_stamp(
        self, default_routes
    ):
        # Set-valued companion to the per-route pin above. Adding a
        # streaming route is the moment the stamp is most likely to be
        # copy-pasted along with the rest of the route block --
        # ConsumeDurableEventsWithAcks and ManageDeadLetteredEvents both
        # borrow a DURABLE-pool channel, so stamping either would
        # misclassify a durable stream as re-routable non-durable traffic.
        stamped = {
            (proxy, prefix)
            for proxy, routes in default_routes.items()
            for prefix, route in routes.items()
            if "requestHeadersPolicy" in route
        }

        assert stamped == {STAMPED_ROUTE}


def _effective_strategy(route: dict) -> str:
    """The strategy Envoy will actually use for this route.

    Shape-agnostic on purpose. The chart currently renders the default
    EXPLICITLY (`strategy: RoundRobin`), but omitting the block entirely is
    byte-equivalent in effect, because Contour falls back to RoundRobin
    when no policy is supplied. A test written against the effective value
    keeps holding if the chart later switches between those two shapes,
    which is what makes it safe to pin "never WeightedLeastRequest by
    default" separately from the literal render.
    """
    policy = route.get("loadBalancerPolicy", {})
    return policy.get("strategy", CONTOUR_DEFAULT_STRATEGY)


class TestSteeringStrategy:
    """The streaming routes' load-balancer strategy, SDD SR-3.6.

    RoundRobin is the default and must stay the default. This is not
    inertia: WeightedLeastRequest is actively wrong for the deployment
    profile we ship into, because Envoy counts only the streams IT
    routed. Cluster-internal clients reach the service directly, so their
    long-lived streams are invisible to Envoy -- and least-request then
    becomes anti-correlated with true load. The pod carrying the most
    invisible streams looks emptiest and turns into a magnet for new
    external streams (the invisible-load magnet), which is strictly worse
    than 1/N placement for a sticky-heavy fleet. WeightedLeastRequest is
    documented as the recommendation for predominantly PROXIED
    deployments only, and is reachable as a value -- it is not the
    default. Before flipping this default, read SR-3.6 and check the
    per-pod stream gauges for sticky skew.

    Every strategy assertion here is exact string equality against a
    named constant, never a substring or a truthiness check, and that is
    load-bearing. Contour's HTTPProxy API specifies that "if an unknown
    strategy name is specified or no policy is supplied, the default
    RoundRobin policy is used" -- so a typo'd strategy renders happily,
    passes admission, and silently degrades to RoundRobin with no error
    anywhere in the cluster. A test that only checks the key is present,
    or that the rendered text contains "LeastRequest", would pass against
    `WeightedLeastRequst` and the operator's chosen steering would never
    take effect. Only the exact literal catches it.

    Steering is also strictly a STREAMING-route concern: these are the
    long-lived connections whose placement matters. A strategy that
    leaked onto the `/` CRUD catch-all is a scope bug, not a harmless
    extra -- Contour hashes the strategy into the Envoy cluster name, so
    it would split the catch-all's connection pool and rename its stats.
    """

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_route_defaults_to_round_robin(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["loadBalancerPolicy"]

        assert policy["strategy"] == ROUND_ROBIN

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_route_default_is_never_weighted_least_request(
        self, default_routes, proxy, prefix
    ):
        # Shape-agnostic companion to the literal test above: survives a
        # later switch between explicit RoundRobin and omission.
        effective = _effective_strategy(default_routes[proxy][prefix])

        assert effective != WEIGHTED_LEAST_REQUEST

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_override_steers_every_streaming_route(self, wlr_routes, proxy, prefix):
        policy = wlr_routes[proxy][prefix]["loadBalancerPolicy"]

        assert policy["strategy"] == WEIGHTED_LEAST_REQUEST

    @pytest.mark.parametrize("proxy, prefix", ALL_ROUTES)
    def test_empty_strategy_omits_the_policy_entirely(
        self, empty_strategy_routes, proxy, prefix
    ):
        assert "loadBalancerPolicy" not in empty_strategy_routes[proxy][prefix]

    @pytest.mark.parametrize("prefix", ROUTE_ORDER[GRPC_PROXY][:-1])
    def test_per_protocol_override_steers_the_grpc_streaming_routes(
        self, grpc_only_wlr_routes, prefix
    ):
        policy = grpc_only_wlr_routes[GRPC_PROXY][prefix]["loadBalancerPolicy"]

        assert policy["strategy"] == WEIGHTED_LEAST_REQUEST

    @pytest.mark.parametrize("prefix", ROUTE_ORDER[REST_PROXY][:-1])
    def test_per_protocol_override_leaves_the_rest_routes_on_the_default(
        self, grpc_only_wlr_routes, prefix
    ):
        policy = grpc_only_wlr_routes[REST_PROXY][prefix]["loadBalancerPolicy"]

        assert policy["strategy"] == ROUND_ROBIN

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_carries_no_policy_by_default(
        self, default_routes, proxy, prefix
    ):
        assert "loadBalancerPolicy" not in default_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_carries_no_policy_under_an_override(
        self, wlr_routes, proxy, prefix
    ):
        assert "loadBalancerPolicy" not in wlr_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy", list(ROUTE_ORDER))
    def test_route_set_and_order_are_unchanged(self, default_routes, proxy):
        # The "no collateral change" pin. A literal golden-file compare is
        # deliberately avoided -- it would fail on any unrelated chart
        # edit -- so the route inventory and each route's other policies
        # are pinned individually here and just below.
        assert list(default_routes[proxy]) == ROUTE_ORDER[proxy]

    @pytest.mark.parametrize("proxy, prefix", ALL_ROUTES)
    def test_every_route_keeps_its_other_policies(self, default_routes, proxy, prefix):
        route = default_routes[proxy][prefix]

        assert {"timeoutPolicy", "responseHeadersPolicy", "services"} <= set(route)

    @pytest.mark.parametrize("proxy, prefix", ALL_ROUTES)
    def test_every_route_keeps_a_backend_service(self, default_routes, proxy, prefix):
        assert default_routes[proxy][prefix]["services"]


class TestBackendProtocol:
    """The upstream protocol Contour speaks to the backend, per route.

    `services[].protocol: h2c` is what makes a route carry gRPC at all:
    without it Contour proxies HTTP/1.1 upstream and the RPC does not work
    over the route -- a gRPC route added without this line is worse than
    no route. Its absence on the REST proxy is equally load-bearing in the
    other direction: the REST backend is a uvicorn HTTP/1.1 server, so an
    h2c that leaked onto the SSE routes would break them the same way.

    The two proxies reach their value by two INDEPENDENT template
    mechanisms, which is why the catch-all is pinned separately here
    rather than riding along on the streaming routes. The four gRPC
    streaming routes each hardcode a literal `protocol: h2c` line. The `/`
    catch-all is emitted once for BOTH proxies from the shared route block
    at the end of http-proxy.yaml, and derives the key from a ternary on
    the per-proxy `$config.protocol` -- "h2c" for gRPC, "" for REST -- so
    an edit there moves the gRPC catch-all and the REST routes together
    while leaving all four literals untouched. Inverting that ternary
    rendered the gRPC catch-all with no protocol at all, silently breaking
    the three unary queue-CRUD RPCs through the proxy, and every test in
    this package still passed; these two catch-all-aware tests are why it
    cannot happen again.
    """

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_grpc_streaming_route_speaks_h2c_to_the_backend(
        self, default_routes, proxy, prefix
    ):
        services = default_routes[proxy][prefix]["services"]

        assert all(service[PROTOCOL_KEY] == H2C_PROTOCOL for service in services)

    def test_grpc_catch_all_speaks_h2c_to_the_backend(self, default_routes):
        # The catch-all fronts the three unary queue-CRUD RPCs, which are
        # gRPC exactly like the streaming ones -- it is not an HTTP/1.1
        # fallback route. Distinct from the test above because it exercises
        # the ternary rather than the literals.
        services = default_routes[GRPC_PROXY][CATCH_ALL_PREFIX]["services"]

        assert all(service[PROTOCOL_KEY] == H2C_PROTOCOL for service in services)

    @pytest.mark.parametrize("proxy, prefix", REST_ROUTES)
    def test_rest_route_carries_no_backend_protocol(
        self, default_routes, proxy, prefix
    ):
        # The REST catch-all shares the ternary with the gRPC one, so a
        # change that hardcodes h2c into the shared block -- or a REST
        # `protocol` value added to the $proxies dict -- lands here. The
        # SSE routes are included because they are the copy-paste target
        # for the gRPC routes' literal line.
        services = default_routes[proxy][prefix]["services"]

        assert all(PROTOCOL_KEY not in service for service in services)
