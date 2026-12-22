# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The streaming routes' retry policy and timeouts, and a route per streaming RPC."""

import shutil

import pytest
from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2

from tests.helm.http_proxy_streaming_template.proxy_routes import (
    CAPACITY_REFUSAL_RETRY_CONDITIONS,
    CATCH_ALL_IDLE_TIMEOUT,
    CATCH_ALL_PREFIX,
    CATCH_ALL_RESPONSE_TIMEOUT,
    CONSUME_DURABLE_PREFIX,
    CONSUME_DURABLE_WITH_ACKS_PREFIX,
    CONSUME_NON_DURABLE_PREFIX,
    CREATE_DURABLE_QUEUE_PATH,
    DEFAULT_RETRY_COUNT,
    DEFAULT_UNARY_RETRY_COUNT,
    DELETE_DURABLE_QUEUE_PATH,
    GRPC_PROXY,
    GRPC_RETRY_CONDITION,
    GRPC_SERVICE_NAME,
    GRPC_STREAMING_RETRY_ON,
    GRPC_STREAMING_ROUTES,
    GRPC_STREAM_IDLE_TIMEOUT,
    IDLE_TIMEOUT_KEY,
    MANAGE_DLQ_PREFIX,
    NON_STREAMING_ROUTES,
    OVERRIDE_RETRY_COUNT,
    PER_TRY_TIMEOUT_KEY,
    RESPONSE_TIMEOUT_KEY,
    REST_PROXY,
    REST_RETRY_CONDITION,
    REST_STREAMING_RETRY_ON,
    REST_STREAMING_ROUTES,
    REST_STREAM_IDLE_TIMEOUT,
    REST_STREAM_V1BETA_PREFIX,
    REST_STREAM_V1_PREFIX,
    RETRIABLE_STATUS_CODES_KEY,
    RETRIES_DISABLED_COUNT,
    RETRY_COUNT_KEY,
    RETRY_ON_KEY,
    RETRY_POLICY_KEY,
    SHED_STATUS_CODE,
    STREAMING_ROUTES,
    STREAM_RESPONSE_TIMEOUT,
    UPDATE_DURABLE_QUEUE_PATH,
    retry_conditions,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def _streaming_rpc_prefixes() -> set[str]:
    """The route prefix every streaming RPC of the service needs, from the proto.

    Read from the compiled descriptor rather than listed by hand, so a
    streaming RPC added to event_consumer.proto shows up here without any
    edit to this module -- which is what makes the recurrence guard below
    a guard rather than a second hand-maintained list that drifts the same
    way the chart did. `pkg.Service.Method` maps to the Contour prefix
    `/pkg.Service/Method`.
    """
    service = event_consumer_pb2.DESCRIPTOR.services_by_name[GRPC_SERVICE_NAME]
    return {
        f"/{service.full_name}/{method.name}"
        for method in service.methods
        if method.client_streaming or method.server_streaming
    }


def _unary_rpc_paths() -> set[str]:
    """The path every unary RPC of the service is served on, from the proto.

    The exact complement of _streaming_rpc_prefixes, read from the same
    descriptor for the same reason: a unary RPC added to
    event_consumer.proto has to show up here with no edit to this module.
    These are full RPC PATHS, not route prefixes -- the distinction is the
    whole point of the third-direction test below, which checks that no
    such path is prefix-captured by a dedicated streaming route. They
    belong on the catch-all.
    """
    service = event_consumer_pb2.DESCRIPTOR.services_by_name[GRPC_SERVICE_NAME]
    return {
        f"/{service.full_name}/{method.name}"
        for method in service.methods
        if not (method.client_streaming or method.server_streaming)
    }


class TestStreamingRouteRetryPolicy:
    """The streaming routes' retry policy, SDD SR-3.7.

    This policy is what makes Task 2's class-aware shed invisible to
    clients: a shed stream is re-placed on a less-loaded pod by Envoy
    instead of surfacing a capacity refusal. The service's API contract
    already tells clients to reconnect until they land on a pod with
    capacity (event_consumer.proto) -- the retry policy performs that
    documented remedy transparently, before the client ever sees an error.

    Scope, asserted exactly rather than merely spot-checked: THIS policy
    lands on ALL FOUR streaming gRPC routes (ConsumeDurableEvents,
    ConsumeDurableEventsWithAcks, ConsumeNonDurableEvents and
    ManageDeadLetteredEvents) and on both REST streaming routes, and on
    nothing else. Every streaming RPC is included because
    RESOURCE_EXHAUSTED is the pod-local refusal on ALL of these paths, and
    each one raises it before any response commits -- the durable-pool
    paths are not exempt just because their pool is smaller.

    The `/` catch-all does carry a retryPolicy of its own (Issue b.7mz,
    pinned by TestUnaryRouteRetryPolicy), but it is a DIFFERENT policy and
    keeping the two apart is a CORRECTNESS boundary, not tidiness. The
    catch-all fronts the queue CRUD calls, and silently re-issuing a
    create or delete that may already have been applied is a hazard the
    client cannot detect -- so the catch-all retries only on
    connect-failure and refused-stream, both of which mean Envoy never
    delivered the request to an application at all. This policy's
    capacity-refusal conditions do not have that property:
    resource-exhausted and the 503-via-retriable-status-codes pair are
    app-GENERATED refusals, safe to replay only because a streaming
    route's refusal is raised pre-admission, before any response commits.
    That reasoning is specific to the streaming routes and does not
    transfer, so the tests below pin that the capacity-refusal conditions
    never reach the catch-all. The reverse direction is deliberate: the
    streaming routes also carry the catch-all's provably-unsent pair,
    because a stream open refused by a terminating pod is just as
    undelivered as a unary call refused by one.

    The `enabled` switches are independent too: turning this one off must
    not disturb the catch-all's block, and vice versa. See
    TestRetryOffSwitchesAreIndependent.

    Every assertion reads the PARSED structure, never the rendered text.
    Contour honours `retriableStatusCodes` only when `retryOn` contains
    `retriable-status-codes`, so a chart carrying one without the other is
    inert while still containing both strings somewhere; and the status
    codes are `[]uint32`, so a quoted "503" is a render that only fails at
    apply time in the cluster. A substring scan sees neither problem.
    """

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_grpc_consume_route_carries_a_retry_policy(
        self, default_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY in default_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_grpc_consume_route_retries_on_resource_exhausted(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert GRPC_RETRY_CONDITION in policy[RETRY_ON_KEY]

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_grpc_consume_route_carries_no_retriable_status_codes(
        self, default_routes, proxy, prefix
    ):
        # HTTP status codes are meaningless on the gRPC routes -- a gRPC
        # capacity refusal rides an HTTP 200 with a trailer.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert RETRIABLE_STATUS_CODES_KEY not in policy

    def test_the_grpc_resource_exhausted_route_set_is_exactly_the_streaming_rpcs(
        self, default_routes
    ):
        # Keyed on the CONDITION, not on the mere presence of a
        # retryPolicy: since b.7mz the catch-all carries a retryPolicy
        # too, so "has a retryPolicy" no longer separates the two
        # classes of route and a presence-keyed set would be satisfied by
        # the streaming policy leaking onto the catch-all.
        with_resource_exhausted = {
            prefix
            for prefix, route in default_routes[GRPC_PROXY].items()
            if GRPC_RETRY_CONDITION in retry_conditions(route)
        }

        # Spelled out rather than derived from GRPC_STREAMING_ROUTES: this
        # is the one place the retry SCOPE is stated independently, so
        # widening the streaming-route list alone cannot quietly widen it.
        assert with_resource_exhausted == {
            CONSUME_DURABLE_PREFIX,
            CONSUME_DURABLE_WITH_ACKS_PREFIX,
            CONSUME_NON_DURABLE_PREFIX,
            MANAGE_DLQ_PREFIX,
        }

    def test_the_rest_status_code_retry_route_set_is_exactly_the_sse_routes(
        self, default_routes
    ):
        # The REST-side companion, stated independently for the same
        # reason. The REST catch-all carries the b.7mz policy, so the
        # separator here is the retriable-status-codes token.
        with_status_code_retry = {
            prefix
            for prefix, route in default_routes[REST_PROXY].items()
            if REST_RETRY_CONDITION in retry_conditions(route)
        }

        assert with_status_code_retry == {
            REST_STREAM_V1BETA_PREFIX,
            REST_STREAM_V1_PREFIX,
        }

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_route_retry_on_is_exactly_its_condition_list(
        self, default_routes, proxy, prefix
    ):
        # Exact, so the route carries its protocol's capacity-refusal
        # condition plus the provably-unsent pair and nothing else -- in
        # particular never 5xx, reset or unavailable, which could replay a
        # stream the application already answered.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]
        expected = (
            GRPC_STREAMING_RETRY_ON if proxy == GRPC_PROXY else REST_STREAMING_RETRY_ON
        )

        assert policy[RETRY_ON_KEY] == expected

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_rest_streaming_route_carries_a_retry_policy(
        self, default_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY in default_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_rest_streaming_route_retries_on_the_status_code_token(
        self, default_routes, proxy, prefix
    ):
        # Deliberately separate from the status-code test below: this token
        # is the PRECONDITION for retriableStatusCodes being read at all, so
        # a chart with the codes but not the token must fail distinctly
        # from one with neither.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert REST_RETRY_CONDITION in policy[RETRY_ON_KEY]

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_rest_streaming_route_retries_on_the_shed_status_code(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert SHED_STATUS_CODE in policy[RETRIABLE_STATUS_CODES_KEY]

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_rest_streaming_status_codes_render_as_integers(
        self, default_routes, proxy, prefix
    ):
        # []uint32 in the CRD: a quoted "503" is rejected only at apply
        # time in the cluster, so the render is where it has to be caught.
        codes = default_routes[proxy][prefix][RETRY_POLICY_KEY][
            RETRIABLE_STATUS_CODES_KEY
        ]

        assert all(type(code) is int for code in codes)

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_route_never_emits_a_per_try_timeout(
        self, default_routes, proxy, prefix
    ):
        # Permanent pin. Envoy applies perTryTimeout to the INITIAL attempt
        # as well as to the retries, so any value shorter than a stream's
        # lifetime would cut healthy streams -- and these routes run a 240m
        # response timeout. There is no safe value to set here; the correct
        # response to this test failing is to remove the key, not to raise
        # it.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert PER_TRY_TIMEOUT_KEY not in policy

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_default_render_sets_a_retry_count(self, default_routes, proxy, prefix):
        # Boundedness, asserted on the DEFAULT render across the next four
        # tests. The count=0 and enabled=false override tests below are
        # deliberately exempt -- they pin the dig-not-default choice and
        # the omission path respectively.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert RETRY_COUNT_KEY in policy

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_default_retry_count_is_an_integer(self, default_routes, proxy, prefix):
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert type(policy[RETRY_COUNT_KEY]) is int

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_default_retry_count_does_not_disable_retries(
        self, default_routes, proxy, prefix
    ):
        # -1 is not an off-switch but is still wrong to emit: Contour maps
        # it to numRetries = 0 and Envoy guards NumRetries > 0, so it
        # silently collapses to Envoy's default of 1 -- a policy that reads
        # as deliberately tuned while being the default. It is also
        # schema-rejected below Contour v1.22.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] != RETRIES_DISABLED_COUNT

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_default_retry_count_is_bounded_and_positive(
        self, default_routes, proxy, prefix
    ):
        # Bounded is the whole point: at fleet-wide saturation the retries
        # must exhaust into the documented 503 / RESOURCE_EXHAUSTED and let
        # the client back off, rather than storm the remaining pods.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] >= 1

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_default_retry_count_is_two(self, default_routes, proxy, prefix):
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == DEFAULT_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_carries_no_capacity_refusal_condition(
        self, default_routes, proxy, prefix
    ):
        # Was "the catch-all carries no retryPolicy at all", which b.7mz
        # deliberately made false. The boundary it was really guarding --
        # no app-generated refusal is ever replayed on a CRUD call -- is
        # unchanged and is what is asserted now.
        #
        # Read through retry_conditions so the claim stands on its own:
        # this test is about the streaming policy not LEAKING here, and
        # must not also fail (with a confusing KeyError) when the
        # catch-all's own policy has gone missing. That defect belongs to
        # TestUnaryRouteRetryPolicy, which names it precisely.
        conditions = retry_conditions(default_routes[proxy][prefix])

        assert not CAPACITY_REFUSAL_RETRY_CONDITIONS & set(conditions)

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_carries_no_retriable_status_codes(
        self, default_routes, proxy, prefix
    ):
        # The other half of the REST streaming policy. Contour reads this
        # key only alongside the retriable-status-codes token, so on its
        # own it is inert -- but its presence would mean the streaming
        # block had been rendered onto this route. Defaulted for the same
        # reason as the test above: a leak pin, not a presence pin.
        policy = default_routes[proxy][prefix].get(RETRY_POLICY_KEY, {})

        assert RETRIABLE_STATUS_CODES_KEY not in policy

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_streaming_count_override_does_not_reach_the_catch_all(
        self, raised_count_routes, proxy, prefix
    ):
        # The values keys are separate blocks: raising the STREAMING count
        # must leave the catch-all on its own default. A collapsed helper,
        # or an $unaryPolicies include pointed at the streaming settings
        # path, lands here.
        policy = raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == DEFAULT_UNARY_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_count_tunable_follows_its_values_key(
        self, raised_count_routes, proxy, prefix
    ):
        policy = raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == OVERRIDE_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_zero_count_renders_literally(self, zero_count_routes, proxy, prefix):
        # Guards the `dig`-not-`default` choice in _helpers.tpl: `default`
        # treats 0 as empty and would silently substitute the chart default
        # of 2, so an operator asking for Envoy's single-attempt behavior
        # would quietly get three.
        policy = zero_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == 0

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_per_protocol_override_raises_the_grpc_count(
        self, grpc_only_raised_count_routes, proxy, prefix
    ):
        policy = grpc_only_raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == OVERRIDE_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_per_protocol_override_leaves_the_rest_count_on_the_default(
        self, grpc_only_raised_count_routes, proxy, prefix
    ):
        policy = grpc_only_raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == DEFAULT_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_per_protocol_override_keeps_the_exact_condition_list(
        self, grpc_only_raised_count_routes, proxy, prefix
    ):
        # The exact-list pin on a non-default render: a per-protocol
        # override must change the count and nothing else, so neither the
        # capacity-refusal condition nor the provably-unsent pair may drop
        # out on either proxy.
        policy = grpc_only_raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]
        expected = (
            GRPC_STREAMING_RETRY_ON if proxy == GRPC_PROXY else REST_STREAMING_RETRY_ON
        )

        assert policy[RETRY_ON_KEY] == expected


class TestStreamingRouteTimeoutEnvelope:
    """The timeout envelope each route runs under.

    This is the surface Issue b.33o was actually about. A streaming RPC
    with no dedicated route does not fail loudly -- it falls to the `/`
    catch-all and inherits `response: 10s` / `idle: 10s`, so the stream is
    severed ten seconds after it goes quiet, but only for clients that
    reach the service THROUGH the proxy. Cluster-internal clients dial the
    Service directly and never see it, which is why the defect survived in
    the chart while the RPC looked healthy everywhere it was exercised.

    The envelope is hardcoded in the template on purpose:
    httpProxy.timeoutPolicy.* tunes the catch-all only. So these values
    are pinned literally, and the catch-all's own 10s/10s is pinned
    alongside them -- an edit that "unified" the two by pointing the
    streaming routes at the configurable block would otherwise pass every
    other test in this package.

    The RESPONSE timeout is uniform: all six streaming routes run 240m,
    so it is asserted once across STREAMING_ROUTES. The IDLE timeout is
    where the protocols diverge, so it stays split -- gRPC streaming idles
    at 240m where SSE idles at 40s, and the asymmetry is deliberate: gRPC
    keepalive PING frames are connection-level and do not reset Envoy's
    per-stream idle timer, so a healthy-but-quiet gRPC stream would be cut
    at 40s. SSE traffic keeps its stream alive with comment frames, which
    do.
    """

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_route_takes_the_long_response_timeout(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["timeoutPolicy"]

        assert policy[RESPONSE_TIMEOUT_KEY] == STREAM_RESPONSE_TIMEOUT

    @pytest.mark.parametrize("proxy, prefix", GRPC_STREAMING_ROUTES)
    def test_grpc_streaming_route_takes_the_long_idle_timeout(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["timeoutPolicy"]

        assert policy[IDLE_TIMEOUT_KEY] == GRPC_STREAM_IDLE_TIMEOUT

    @pytest.mark.parametrize("proxy, prefix", REST_STREAMING_ROUTES)
    def test_rest_streaming_route_keeps_the_sse_idle_timeout(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["timeoutPolicy"]

        assert policy[IDLE_TIMEOUT_KEY] == REST_STREAM_IDLE_TIMEOUT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_keeps_the_short_response_timeout(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["timeoutPolicy"]

        assert policy[RESPONSE_TIMEOUT_KEY] == CATCH_ALL_RESPONSE_TIMEOUT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_keeps_the_short_idle_timeout(
        self, default_routes, proxy, prefix
    ):
        policy = default_routes[proxy][prefix]["timeoutPolicy"]

        assert policy[IDLE_TIMEOUT_KEY] == CATCH_ALL_IDLE_TIMEOUT


class TestEveryStreamingRpcHasADedicatedRoute:
    """Recurrence guard for Issue b.33o, read from the proto descriptor.

    b.33o was not a typo, it was a MISSING entry: ConsumeDurableEventsWithAcks
    and ManageDeadLetteredEvents were added to event_consumer.proto and the
    chart was never widened, so both landed on the catch-all's 10s idle
    timeout through the proxy. Nothing in the chart, the proto, or the
    service could notice -- the two artifacts have no link between them.

    These tests are that link. The RPC side is derived from the compiled
    descriptor, never listed by hand, so the next streaming RPC added to
    the proto fails this test on the commit that adds it rather than in
    production months later. The correct response to a failure here is to
    add the route to templates/http-proxy.yaml (and to STREAMING_ROUTES
    and ROUTE_ORDER in proxy_routes.py), not to relax the assertion.

    The correspondence is pinned in THREE directions. A missing route is
    the b.33o defect itself. A leftover route with no matching RPC is the
    same defect one rename later: Contour matches conditions[].prefix as a
    plain STRING prefix, so a renamed RPC silently stops matching its old
    route and drops onto the catch-all, while the stale route keeps
    rendering and looking like coverage.

    The third direction is that same string-prefix matching pointed the
    other way: because Contour sorts routes longest-prefix-first and does
    not match on path SEGMENTS, a future unary RPC whose name merely
    extends a streaming one -- ConsumeDurableEventsStatus, say -- would be
    captured by the ConsumeDurableEvents route by name coincidence. It
    would inherit the 240m envelope, which is merely odd, and the
    STREAMING retryPolicy, which is not. Since Issue b.7mz the catch-all
    carries a retryPolicy of its own, so the hazard is no longer "a unary
    call would acquire retries" -- it is that it would acquire the WRONG
    ones. The catch-all's policy replays only failures Envoy raised
    before the request reached an application; the streaming policy
    replays an app-generated RESOURCE_EXHAUSTED, which on a queue-CRUD
    call may follow work that was really done and is undetectable to the
    client. So no unary RPC path may be prefix-captured by any dedicated
    route.
    """

    def test_the_descriptor_yields_the_known_streaming_rpcs(self):
        # Non-vacuity pin: the two set-difference tests below both pass
        # trivially if the descriptor traversal ever yields nothing.
        assert _streaming_rpc_prefixes() == {
            CONSUME_DURABLE_PREFIX,
            CONSUME_DURABLE_WITH_ACKS_PREFIX,
            CONSUME_NON_DURABLE_PREFIX,
            MANAGE_DLQ_PREFIX,
        }

    def test_every_streaming_rpc_has_a_dedicated_grpc_route(self, default_routes):
        missing = _streaming_rpc_prefixes() - set(default_routes[GRPC_PROXY])

        assert not missing, f"streaming RPCs left on the catch-all route: {missing}"

    def test_no_dedicated_grpc_route_outlives_its_rpc(self, default_routes):
        dedicated = set(default_routes[GRPC_PROXY]) - {CATCH_ALL_PREFIX}
        stale = dedicated - _streaming_rpc_prefixes()

        assert not stale, f"routes matching no streaming RPC: {stale}"

    def test_the_descriptor_yields_the_known_unary_rpcs(self):
        # Non-vacuity pin, the companion of the streaming one above: the
        # capture test below passes trivially if the traversal ever yields
        # no unary RPCs at all.
        assert _unary_rpc_paths() == {
            CREATE_DURABLE_QUEUE_PATH,
            DELETE_DURABLE_QUEUE_PATH,
            UPDATE_DURABLE_QUEUE_PATH,
        }

    def test_no_unary_rpc_is_captured_by_a_dedicated_route(self, default_routes):
        # str.startswith, not a segment comparison, because that is
        # exactly how Contour matches a `prefix:` condition. The correct
        # response to a failure here is to leave the unary RPC on the
        # catch-all -- either by naming it so it does not extend a
        # streaming RPC's name, or by giving it its own route with the
        # catch-all's timeouts and the catch-all's narrow connect-level
        # retryPolicy, never the streaming one.
        dedicated = set(default_routes[GRPC_PROXY]) - {CATCH_ALL_PREFIX}
        captured = {
            (path, prefix)
            for path in _unary_rpc_paths()
            for prefix in dedicated
            if path.startswith(prefix)
        }

        assert not captured, f"unary RPCs captured by a streaming route: {captured}"
