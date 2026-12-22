# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The catch-all's own retry policy, and the independence of the two off-switches."""

import shutil

import pytest

from tests.helm.http_proxy_streaming_template.proxy_routes import (
    ALL_ROUTES,
    CATCH_ALL_PREFIX,
    DEFAULT_UNARY_RETRY_COUNT,
    GRPC_PROXY,
    NON_STREAMING_ROUTES,
    OVERRIDE_RETRY_COUNT,
    PER_TRY_TIMEOUT_KEY,
    REST_PROXY,
    RETRIES_DISABLED_COUNT,
    RETRY_COUNT_KEY,
    RETRY_ON_KEY,
    RETRY_POLICY_KEY,
    STREAMING_ROUTES,
    STREAMING_ROUTE_CONDITIONS,
    UNARY_RETRY_CONDITIONS,
    UNSAFE_RETRY_CONDITIONS,
    retry_conditions,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


class TestUnaryRouteRetryPolicy:
    """The `/` catch-all route's retry policy, Issue b.7mz.

    The defect: during a rolling upgrade the -envoy Service publishes
    not-ready addresses, so Contour keeps a terminating pod in the
    load-balancer set until the pod OBJECT is deleted -- which is after
    the container has exited. In the window between the app's servers
    stopping and the pod going away, Envoy still selects that pod and
    every unary call landing there surfaces to the client as a 503 UF. A
    longer shutdown settle delay cannot close it, because it postpones the
    app stop and the pod deletion by the same amount; the remedy is this
    retry.

    Why a retry is admissible on a route fronting NON-IDEMPOTENT queue
    CRUD, which the pre-b.7mz chart deliberately left retry-free: both
    conditions are provably-unsent. connect-failure is a failed or
    timed-out upstream TCP connect, and refused-stream is an upstream
    REFUSED_STREAM reset, which a gRPC server's graceful GOAWAY produces
    for any stream above its last-stream-id. In both cases no application
    ever saw the request, so a replay on a fresh pod selection cannot
    duplicate work. That is a narrower claim than "retries are safe here"
    and the tests below are written to hold the chart to exactly it --
    UNSAFE_RETRY_CONDITIONS is pinned as a negative because the failure
    mode is a widened list, not a missing one, and a widened list looks
    like a better fix right up until it double-creates a queue.

    Exactness matters in the other direction too: an EMPTY retryOn is not
    "no conditions" -- Contour substitutes 5xx, precisely the unsafe
    policy ruled out above. So the list is asserted with == against
    UNARY_RETRY_CONDITIONS rather than by membership, and the only
    supported off-switch is enabled: false, which omits the block.

    The residual is known and deliberately NOT papered over by these
    tests: the REST leg is HTTP/1.1 and has no refused-stream analogue,
    so a pooled keep-alive connection to a terminating pod that Envoy
    finds dead at dispatch (response flag UC) is not retried. No
    assertion here claims otherwise.
    """

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_carries_a_retry_policy(self, default_routes, proxy, prefix):
        assert RETRY_POLICY_KEY in default_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_retries_on_exactly_the_connect_level_conditions(
        self, default_routes, proxy, prefix
    ):
        # List equality, not membership: order and exact membership are
        # both pinned, so a third token added "while we're here" fails.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_ON_KEY] == UNARY_RETRY_CONDITIONS

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    @pytest.mark.parametrize("condition", UNSAFE_RETRY_CONDITIONS)
    def test_catch_all_never_retries_on_an_unsafe_condition(
        self, default_routes, proxy, prefix, condition
    ):
        # Redundant with the equality pin above by construction, and kept
        # anyway: this one names WHICH token was admitted in its failure
        # output, and it is the test a future widening of the list has to
        # be argued past rather than merely rebaselined. Defaulted read,
        # so it fails ONLY on an admitted unsafe token -- a route with no
        # policy at all satisfies this claim, and the separate presence
        # pin above is what catches that.
        conditions = retry_conditions(default_routes[proxy][prefix])

        assert condition not in conditions

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_never_emits_a_per_try_timeout(
        self, default_routes, proxy, prefix
    ):
        # Same permanent pin as on the streaming routes, and for a reason
        # that survives the short 10s envelope here: Envoy applies
        # perTryTimeout to the INITIAL attempt too, so it is a second,
        # silently-shorter response deadline layered under
        # httpProxy.timeoutPolicy.response. The correct response to this
        # failing is to remove the key.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert PER_TRY_TIMEOUT_KEY not in policy

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_default_unary_retry_count_is_three(self, default_routes, proxy, prefix):
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == DEFAULT_UNARY_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_default_unary_retry_count_is_an_integer(
        self, default_routes, proxy, prefix
    ):
        # `count` is int64 in the CRD; a quoted "3" is rejected only at
        # apply time in the cluster, so the render is where to catch it.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert type(policy[RETRY_COUNT_KEY]) is int

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_default_unary_retry_count_does_not_disable_retries(
        self, default_routes, proxy, prefix
    ):
        # -1 is not an off-switch: Contour maps it to numRetries = 0 and
        # Envoy guards NumRetries > 0, so it collapses to Envoy's default
        # of 1 while reading as deliberately tuned.
        policy = default_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] != RETRIES_DISABLED_COUNT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_shared_count_override_reaches_both_catch_alls(
        self, unary_raised_count_routes, proxy, prefix
    ):
        # Proves the number follows httpProxy.unary.retryPolicy.count
        # rather than being a hardcoded literal that matches the default.
        policy = unary_raised_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == OVERRIDE_RETRY_COUNT

    def test_per_protocol_override_raises_the_rest_catch_all_count(
        self, rest_only_unary_raised_count_routes
    ):
        # The block participates in the per-protocol deep-merge like every
        # other key under httpProxy.
        route = rest_only_unary_raised_count_routes[REST_PROXY][CATCH_ALL_PREFIX]

        assert route[RETRY_POLICY_KEY][RETRY_COUNT_KEY] == OVERRIDE_RETRY_COUNT

    def test_per_protocol_override_leaves_the_grpc_catch_all_count_alone(
        self, rest_only_unary_raised_count_routes
    ):
        # The half of the merge that a shared-mutable-dict bug breaks: an
        # override applied to $config.proxySettings in place would raise
        # BOTH proxies and only this assertion would notice.
        route = rest_only_unary_raised_count_routes[GRPC_PROXY][CATCH_ALL_PREFIX]

        assert route[RETRY_POLICY_KEY][RETRY_COUNT_KEY] == DEFAULT_UNARY_RETRY_COUNT

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_zero_count_renders_literally(self, unary_zero_count_routes, proxy, prefix):
        # Guards the `dig`-not-`default` choice in the unary helper:
        # `default` treats 0 as empty and would silently substitute the
        # chart default of 3.
        policy = unary_zero_count_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_COUNT_KEY] == 0

    def test_per_protocol_disable_omits_the_grpc_catch_all_block(
        self, grpc_only_unary_retries_disabled_routes
    ):
        route = grpc_only_unary_retries_disabled_routes[GRPC_PROXY][CATCH_ALL_PREFIX]

        assert RETRY_POLICY_KEY not in route

    def test_per_protocol_disable_leaves_the_rest_catch_all_block(
        self, grpc_only_unary_retries_disabled_routes
    ):
        route = grpc_only_unary_retries_disabled_routes[REST_PROXY][CATCH_ALL_PREFIX]

        assert RETRY_POLICY_KEY in route

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_blanking_the_whole_unary_block_omits_the_policy(
        self, no_unary_block_routes, proxy, prefix
    ):
        # The helper's `.settings.unary | default dict` guard. An operator
        # can reach this state with `--set httpProxy.unary=null` or by
        # replacing the block wholesale in a values file; a render ERROR
        # here would take the whole chart down, so the render succeeding
        # is as much of the contract as the omission is.
        assert RETRY_POLICY_KEY not in no_unary_block_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_blanking_the_unary_retry_policy_omits_the_policy(
        self, no_unary_retry_policy_routes, proxy, prefix
    ):
        # The `($unary.retryPolicy).enabled` parenthesised-nil guard, one
        # level down from the test above.
        assert RETRY_POLICY_KEY not in no_unary_retry_policy_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_routes_keep_their_policy_when_the_unary_block_is_blank(
        self, no_unary_block_routes, proxy, prefix
    ):
        # Scope pin on the omission above: blanking the UNARY block must
        # cost the catch-all its policy and nothing else. The two policies
        # come from separate helpers, and a nil guard written one level
        # too high -- on the shared route-policy include rather than on
        # `.settings.unary` -- would take the streaming policy with it and
        # be invisible to a test that only looked at the catch-all.
        assert RETRY_POLICY_KEY in no_unary_block_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix, condition", STREAMING_ROUTE_CONDITIONS)
    def test_streaming_retry_conditions_survive_a_blank_unary_block(
        self, no_unary_block_routes, proxy, prefix, condition
    ):
        # Presence alone would be satisfied by a surviving block with an
        # EMPTY retryOn, which Contour reads as 5xx -- so the surviving
        # policy's content is pinned too, per protocol.
        conditions = retry_conditions(no_unary_block_routes[proxy][prefix])

        assert condition in conditions

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_route_survives_a_blank_unary_block(
        self, no_unary_block_routes, proxy, prefix
    ):
        # Non-vacuity companion: the omission test above would also pass
        # if blanking httpProxy.unary had wiped the catch-all route --
        # or the whole render -- rather than just its retry policy.
        assert no_unary_block_routes[proxy][prefix]["services"]

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_routes_keep_their_policy_when_the_retry_policy_is_blank(
        self, no_unary_retry_policy_routes, proxy, prefix
    ):
        # The same scope pin one level down, on the
        # httpProxy.unary.retryPolicy=null render.
        assert RETRY_POLICY_KEY in no_unary_retry_policy_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix, condition", STREAMING_ROUTE_CONDITIONS)
    def test_streaming_retry_conditions_survive_a_blank_unary_retry_policy(
        self, no_unary_retry_policy_routes, proxy, prefix, condition
    ):
        # Content companion to the presence pin above, matching the one the
        # unary-block=null render already has: a nil guard written one level
        # too low would leave the streaming block standing with an EMPTY
        # retryOn, which Contour reads as 5xx -- retrying the very
        # non-idempotent calls this policy exists to keep retry-free.
        conditions = retry_conditions(no_unary_retry_policy_routes[proxy][prefix])

        assert condition in conditions

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_catch_all_route_survives_a_blank_unary_retry_policy(
        self, no_unary_retry_policy_routes, proxy, prefix
    ):
        # The non-vacuity companion the retryPolicy=null omission test
        # never had.
        assert no_unary_retry_policy_routes[proxy][prefix]["services"]


class TestRetryOffSwitchesAreIndependent:
    """`httpProxy.streaming` and `httpProxy.unary` have separate off-switches.

    Before Issue b.7mz there was one retry policy in the chart and one
    switch, and a single parametrized test over ALL_ROUTES covered it.
    There are now two policies whose safety arguments are unrelated -- the
    streaming one replays a pre-admission capacity refusal, the unary one
    replays a request that was never delivered -- so an operator turning
    one off must not silently lose the other. That independence is the
    concern this class owns; the CONTENT of each policy is pinned by
    TestStreamingRouteRetryPolicy and TestUnaryRouteRetryPolicy.

    Omission is the documented -- and only -- way to turn either off.
    count: -1 does not do it: Contour maps it to numRetries = 0, i.e.
    Envoy's default of 1 retry.
    """

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_streaming_switch_omits_every_streaming_block(
        self, retries_disabled_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY not in retries_disabled_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_streaming_switch_leaves_the_catch_all_block(
        self, retries_disabled_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY in retries_disabled_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_streaming_switch_leaves_the_catch_all_conditions_intact(
        self, retries_disabled_routes, proxy, prefix
    ):
        # Presence alone would be satisfied by an EMPTY retryOn, which
        # Contour reads as 5xx -- so the surviving block's content is
        # pinned here too, not just its existence.
        policy = retries_disabled_routes[proxy][prefix][RETRY_POLICY_KEY]

        assert policy[RETRY_ON_KEY] == UNARY_RETRY_CONDITIONS

    @pytest.mark.parametrize("proxy, prefix", NON_STREAMING_ROUTES)
    def test_unary_switch_omits_the_catch_all_block(
        self, unary_retries_disabled_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY not in unary_retries_disabled_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", STREAMING_ROUTES)
    def test_unary_switch_leaves_every_streaming_block(
        self, unary_retries_disabled_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY in unary_retries_disabled_routes[proxy][prefix]

    @pytest.mark.parametrize("proxy, prefix", ALL_ROUTES)
    def test_both_switches_omit_every_retry_policy_block(
        self, all_retries_disabled_routes, proxy, prefix
    ):
        assert RETRY_POLICY_KEY not in all_retries_disabled_routes[proxy][prefix]
