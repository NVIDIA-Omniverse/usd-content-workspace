# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Shared names and the render helper for this package's regression pins
# of the per-route policy surface of templates/http-proxy.yaml -- the
# streaming routes' load-balancer steering, retry policy, timeout
# envelope, backend protocol, and the X-Via-Proxy admission stamp, plus
# the correspondence between the proto's streaming RPCs and the routes
# that must exist for them (Issue b.33o).
#
# The `/` catch-all's OWN retry policy is pinned in this package too
# (Issue b.7mz): its connect-failure / refused-stream conditions and the
# narrow provably-unsent argument they rest on, the httpProxy.unary.retryPolicy.*
# tunables that size it, and the independence of its off-switch from the
# streaming one -- the two policies are separate helpers in _helpers.tpl
# and neither may drift onto the other's routes or be lost with it.
#
# Renders are scoped with --show-only templates/http-proxy.yaml because the
# whole-chart render also contains the Deployments, Services and ConfigMap,
# all owned by other test modules. --show-only is safe even at the default
# httpProxy.enabled=false: the template then emits a comment-only document
# rather than erroring, so the flag is set explicitly on every render here.
#
# tests/helm/test_http_proxy_template.py covers a different surface (the
# two resource NAMES and the rendered namespace, via whole-chart substring
# scans) and is deliberately left alone.

import subprocess
from pathlib import Path

import yaml

from tests.helm.conftest import disable_policy_hook

CHART_PATH = Path(__file__).resolve().parents[3] / "helm" / "event-consumer-service"

HTTP_PROXY_TEMPLATE = "templates/http-proxy.yaml"

# The chart renders one HTTPProxy per API surface, named
# <fullname>-<type>; `helm template ec` fixes the release name to "ec".
GRPC_PROXY = "ec-event-consumer-service-grpc"
REST_PROXY = "ec-event-consumer-service-rest"

# Route prefixes, as they appear under each route's conditions[].prefix.
_GRPC_SERVICE = "/nvidia.omniverse.notifications.consumer.v1beta.EventConsumerService"
CONSUME_DURABLE_PREFIX = f"{_GRPC_SERVICE}/ConsumeDurableEvents"
CONSUME_DURABLE_WITH_ACKS_PREFIX = f"{_GRPC_SERVICE}/ConsumeDurableEventsWithAcks"
CONSUME_NON_DURABLE_PREFIX = f"{_GRPC_SERVICE}/ConsumeNonDurableEvents"
MANAGE_DLQ_PREFIX = f"{_GRPC_SERVICE}/ManageDeadLetteredEvents"
REST_STREAM_V1BETA_PREFIX = "/api/v1beta/events/stream"
REST_STREAM_V1_PREFIX = "/api/v1/events/stream"
CATCH_ALL_PREFIX = "/"

# The unary queue-CRUD RPC paths. These are NOT route prefixes: they have
# no dedicated route by design and must land on the `/` catch-all, with
# its short timeouts and -- the part that matters -- the catch-all's OWN
# narrow retry policy rather than the streaming routes' one. See
# TestUnaryRouteRetryPolicy on why only a provably-unsent failure may be
# replayed for a CRUD call, and TestStreamingRouteRetryPolicy on why the
# streaming policy must never reach these paths.
CREATE_DURABLE_QUEUE_PATH = f"{_GRPC_SERVICE}/CreateDurableQueue"
DELETE_DURABLE_QUEUE_PATH = f"{_GRPC_SERVICE}/DeleteDurableQueue"
UPDATE_DURABLE_QUEUE_PATH = f"{_GRPC_SERVICE}/UpdateDurableQueue"

# The six long-lived streaming routes. These are the routes whose
# steering and streaming-retry behavior the sibling Subtasks pin; the
# catch-all routes below carry the short configurable timeouts instead,
# no steering strategy at all, and a separate, much narrower retry policy
# of their own -- they must not pick the streaming block's configuration
# up, in either direction.
STREAMING_ROUTES = [
    (GRPC_PROXY, CONSUME_DURABLE_PREFIX),
    (GRPC_PROXY, CONSUME_DURABLE_WITH_ACKS_PREFIX),
    (GRPC_PROXY, CONSUME_NON_DURABLE_PREFIX),
    (GRPC_PROXY, MANAGE_DLQ_PREFIX),
    (REST_PROXY, REST_STREAM_V1BETA_PREFIX),
    (REST_PROXY, REST_STREAM_V1_PREFIX),
]

NON_STREAMING_ROUTES = [
    (GRPC_PROXY, CATCH_ALL_PREFIX),
    (REST_PROXY, CATCH_ALL_PREFIX),
]

ALL_ROUTES = STREAMING_ROUTES + NON_STREAMING_ROUTES

# Every route of the REST proxy, streaming and catch-all alike. The
# backend protocol is a whole-proxy property rather than a
# streaming-route one -- see TestBackendProtocol -- so the REST side is
# pinned across all of its routes at once.
REST_ROUTES = [route for route in ALL_ROUTES if route[0] == REST_PROXY]

# The routes each proxy renders, in render order. Pinned so an edit that
# adds, drops or reorders a route has to come through these tests.
ROUTE_ORDER = {
    GRPC_PROXY: [
        CONSUME_DURABLE_PREFIX,
        CONSUME_DURABLE_WITH_ACKS_PREFIX,
        CONSUME_NON_DURABLE_PREFIX,
        MANAGE_DLQ_PREFIX,
        CATCH_ALL_PREFIX,
    ],
    REST_PROXY: [
        REST_STREAM_V1BETA_PREFIX,
        REST_STREAM_V1_PREFIX,
        CATCH_ALL_PREFIX,
    ],
}

# The timeout envelope. These are hardcoded in the template, NOT
# operator-tunable: httpProxy.timeoutPolicy.* configures the catch-all
# routes only. The gRPC streaming routes idle at 240m rather than the SSE
# routes' 40s because gRPC keepalive PING frames do not reset Envoy's
# per-stream idle timer, so a quiet-but-healthy stream would be cut at
# 40s. The catch-all's 10s/10s is the values.yaml default and is what a
# streaming RPC WITHOUT a dedicated route silently falls back to -- the
# defect this package's recurrence guard exists to prevent.
STREAM_RESPONSE_TIMEOUT = "240m"
GRPC_STREAM_IDLE_TIMEOUT = "240m"
REST_STREAM_IDLE_TIMEOUT = "40s"
CATCH_ALL_RESPONSE_TIMEOUT = "10s"
CATCH_ALL_IDLE_TIMEOUT = "10s"

RESPONSE_TIMEOUT_KEY = "response"
IDLE_TIMEOUT_KEY = "idle"

# Contour's per-service upstream protocol, set on each entry of a route's
# services[]. Every gRPC route must carry it: without it Contour speaks
# HTTP/1.1 to the backend and gRPC does not work at all over the route.
# Every REST route must NOT: the REST backend is a uvicorn HTTP/1.1
# server, so h2c there would break the SSE routes just as surely.
PROTOCOL_KEY = "protocol"
H2C_PROTOCOL = "h2c"

GRPC_SERVICE_NAME = "EventConsumerService"

# Load-balancer steering. Contour accepts Random, RoundRobin,
# WeightedLeastRequest, Cookie and RequestHash on a route's
# loadBalancerPolicy.strategy.
ROUND_ROBIN = "RoundRobin"
WEIGHTED_LEAST_REQUEST = "WeightedLeastRequest"

# Contour's documented fallback: "If an unknown strategy name is specified
# or no policy is supplied, the default RoundRobin policy is used."
CONTOUR_DEFAULT_STRATEGY = ROUND_ROBIN

STRATEGY_KEY = "httpProxy.streaming.loadBalancerPolicy.strategy"
GRPC_STRATEGY_KEY = "httpProxy.grpc.streaming.loadBalancerPolicy.strategy"

# The admission-class stamp. The value is a STRING: Envoy header values
# are strings, and an unquoted `true` in the template would parse as a
# bool here (and be rejected by Contour in a cluster).
PROXY_STAMP_HEADER = "X-Via-Proxy"
PROXY_STAMP_VALUE = "true"

# The one route the stamp belongs on, and every route it must stay off.
STAMPED_ROUTE = (GRPC_PROXY, CONSUME_NON_DURABLE_PREFIX)
UNSTAMPED_ROUTES = [route for route in ALL_ROUTES if route != STAMPED_ROUTE]

# Contour's retryPolicy CRD keys, named because the JSON keys DO NOT match
# the shorthand used in the SDD/Epic prose, and a wrong key renders happily
# and is then silently dropped by the CRD:
#   * `count` IS the retry count. The Go field is `NumRetries int64` but its
#     JSON tag is `count` (apis/projectcontour/v1/httpproxy.go). A chart
#     emitting a literal `numRetries:` key would be dropped and the count
#     would fall back to Envoy's default of 1, with no error anywhere. Do
#     NOT "fix" these tests to say numRetries.
#   * `retriableStatusCodes` is camelCase, and is respected ONLY when
#     `retryOn` contains the `retriable-status-codes` token -- either half
#     without the other is inert, which is why they are asserted separately.
#   * `perTryTimeout` is deliberately never emitted; see the retry-policy pins.
RETRY_POLICY_KEY = "retryPolicy"
RETRY_COUNT_KEY = "count"
RETRY_ON_KEY = "retryOn"
RETRIABLE_STATUS_CODES_KEY = "retriableStatusCodes"
PER_TRY_TIMEOUT_KEY = "perTryTimeout"

# The STREAMING retry CONDITIONS are fixed by the chart, not
# operator-tunable. The capacity-refusal one mirrors this service's
# capacity-refusal contract exactly -- RESOURCE_EXHAUSTED on gRPC, 503 on
# REST.
GRPC_RETRY_CONDITION = "resource-exhausted"
REST_RETRY_CONDITION = "retriable-status-codes"
SHED_STATUS_CODE = 503

# The capacity-refusal conditions, in either protocol. Used as the
# negative pin on the catch-all: each is an app-GENERATED refusal, safe to
# replay only on a streaming route, so neither may drift onto the
# catch-all's routes.
CAPACITY_REFUSAL_RETRY_CONDITIONS = {GRPC_RETRY_CONDITION, REST_RETRY_CONDITION}

# The provably-unsent pair every streaming route ALSO retries on, after
# its capacity-refusal condition. A terminating pod stays in Envoy's
# endpoint set until its pod object is deleted, after its servers have
# stopped, so a stream opened in that window is refused a connection; the
# request never reached an application, so replaying it is safe. Without
# this pair such a stream open reached the client as UNAVAILABLE / 503
# during every rollout. Exact ordered lists, compared with ==, for the
# same reason as UNARY_RETRY_CONDITIONS below: a dropped, extra, or
# substituted token must fail.
UNDELIVERED_RETRY_CONDITIONS = ["connect-failure", "refused-stream"]
GRPC_STREAMING_RETRY_ON = [GRPC_RETRY_CONDITION, *UNDELIVERED_RETRY_CONDITIONS]
REST_STREAMING_RETRY_ON = [REST_RETRY_CONDITION, *UNDELIVERED_RETRY_CONDITIONS]

# Each streaming route paired with the condition ITS protocol's policy
# must carry. Used where a non-default render has to be shown to still
# carry the STREAMING policy rather than merely some retryPolicy: an
# emptied retryOn is read by Contour as 5xx, so key presence alone is not
# the claim being made.
STREAMING_ROUTE_CONDITIONS = [
    (
        proxy,
        prefix,
        GRPC_RETRY_CONDITION if proxy == GRPC_PROXY else REST_RETRY_CONDITION,
    )
    for proxy, prefix in STREAMING_ROUTES
]

# count: -1 does NOT disable retries. Contour maps it to numRetries = 0 and
# Envoy honours only NumRetries > 0, so -1 behaves exactly like 0 or unset:
# Envoy's default of 1 retry. Below Contour v1.22 the CRD schema rejects it
# outright. The real off-switch is retryPolicy.enabled: false, which omits
# the block entirely. RETRIES_DISABLED_COUNT keeps its historical name: it
# is the sentinel the chart must never emit, not a working off-switch. The
# chart's own default is 2 -- up to three placement attempts in total.
DEFAULT_RETRY_COUNT = 2
RETRIES_DISABLED_COUNT = -1
OVERRIDE_RETRY_COUNT = 5

RETRY_COUNT_VALUES_KEY = "httpProxy.streaming.retryPolicy.count"
RETRY_ENABLED_VALUES_KEY = "httpProxy.streaming.retryPolicy.enabled"
GRPC_RETRY_COUNT_VALUES_KEY = "httpProxy.grpc.streaming.retryPolicy.count"

# The UNARY catch-all route's retry policy (Issue b.7mz), rendered from
# the separate "event-consumer-service.unary-route-policies" helper.
#
# A LIST, not a set, and compared with ==: `retryOn` is an ordered YAML
# sequence and both members are load-bearing individually, so an
# accidental third token, a dropped one, or a substitution must all fail.
# The exactness is the safety property here -- see UNSAFE_RETRY_CONDITIONS
# below and TestUnaryRouteRetryPolicy's docstring.
#
# Same list on BOTH proxies: connect-failure is a TCP-level condition and
# refused-stream an HTTP/2 one that is simply inert against the HTTP/1.1
# REST backend, so the helper takes no `kind` branch.
UNARY_RETRY_CONDITIONS = ["connect-failure", "refused-stream"]

# Conditions that must NEVER appear on the catch-all. Each of them can
# retry a request the application already processed. The HTTP ones: 5xx
# and gateway-error cover app-generated 5xx responses,
# retriable-status-codes makes that operator-configurable,
# retriable-4xx adds Envoy's retriable 4xx class, retriable-headers lets
# the upstream RESPONSE ask for its own replay, and reset covers a stream
# reset that may arrive after the app acted. The gRPC ones --
# resource-exhausted (the streaming routes' capacity-refusal token),
# unavailable, deadline-exceeded, internal and cancelled -- all ride a
# trailer that Envoy sees only AFTER the request reached an application,
# so none of them distinguishes an undelivered call from a completed one.
# All eleven are accepted values in Contour's retryOn enum, so each is a
# render the chart could produce today.
#
# The catch-all fronts the non-idempotent durable-queue create / update /
# delete, and on a unary route Envoy cannot tell an already-processed
# refusal from an undelivered one -- so only provably-unsent conditions
# are admissible there.
#
# `unavailable` is the single most likely future widening: a terminating
# pod surfaces as gRPC UNAVAILABLE, so adding it reads like a more
# thorough fix for the very defect b.7mz is about. It is not -- gRPC
# UNAVAILABLE is not proof of non-delivery, since a server can return it
# from a call whose handler already ran, and the trailer looks identical
# either way. This list is the negative pin such a widening has to be
# argued past, in the Issue, rather than rebaselined here.
UNSAFE_RETRY_CONDITIONS = [
    "5xx",
    "retriable-status-codes",
    "reset",
    "gateway-error",
    "retriable-4xx",
    "retriable-headers",
    "resource-exhausted",
    "unavailable",
    "deadline-exceeded",
    "internal",
    "cancelled",
]

# The chart's unary default is 3 -- up to four delivery attempts in
# total, sized to survive several consecutive selections of terminating
# pods during a rollout. Deliberately a different number from the
# streaming DEFAULT_RETRY_COUNT of 2, so a cross-wired values key or a
# collapsed helper cannot pass by coincidence.
DEFAULT_UNARY_RETRY_COUNT = 3

UNARY_RETRY_COUNT_VALUES_KEY = "httpProxy.unary.retryPolicy.count"
UNARY_RETRY_ENABLED_VALUES_KEY = "httpProxy.unary.retryPolicy.enabled"
REST_UNARY_RETRY_COUNT_VALUES_KEY = "httpProxy.rest.unary.retryPolicy.count"
GRPC_UNARY_RETRY_ENABLED_VALUES_KEY = "httpProxy.grpc.unary.retryPolicy.enabled"

# The whole `unary` block and its `retryPolicy` child, blanked. Both are
# reachable states for an operator who overrides the block wholesale, and
# the helper's `| default dict` guards have to survive them: a render
# ERROR here would be a chart outage, not a missing retry.
UNARY_BLOCK_VALUES_KEY = "httpProxy.unary"
UNARY_RETRY_POLICY_VALUES_KEY = "httpProxy.unary.retryPolicy"

# The retry policy splits by protocol: the gRPC consume routes retry on
# RESOURCE_EXHAUSTED, the REST streaming routes on the 503 status code.
GRPC_STREAMING_ROUTES = [
    (proxy, prefix) for proxy, prefix in STREAMING_ROUTES if proxy == GRPC_PROXY
]
REST_STREAMING_ROUTES = [
    (proxy, prefix) for proxy, prefix in STREAMING_ROUTES if proxy == REST_PROXY
]


def _render(*extra_set: str, show_only: str | None = None) -> str:
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    if show_only is not None:
        args.extend(["--show-only", show_only])
    # Before the caller's own overrides: helm takes the last --set, so an
    # explicit policyHook setting in extra_set still wins.
    disable_policy_hook(args)
    for kv in extra_set:
        args.extend(["--set", kv])
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def routes(*extra_set: str) -> dict[str, dict[str, dict]]:
    """Index the rendered HTTPProxies as {proxy name: {route prefix: route}}.

    Parsed structurally rather than scanned as a substring because every
    question these tests ask is about WHERE a policy landed, not whether
    the chart mentions it anywhere. A whole-chart substring scan cannot
    tell which of the six routes a `requestHeadersPolicy` attached to, so
    a stamp that leaked onto the REST catch-all would still match; it
    cannot see YAML types, so a `value: true` that parsed as a bool would
    read the same as the required string `"true"`; and it cannot tell
    `retryOn` apart from a future `retryOnPolicy` or `retryOnStatusCodes`.

    httpProxy.enabled=true is always injected -- at the default `false`
    the template renders a comment-only document with no routes at all.
    httpProxy.fqdn.domain defaults to `nodomain.none`, so the virtualhost
    needs no override.
    """
    out = _render("httpProxy.enabled=true", *extra_set, show_only=HTTP_PROXY_TEMPLATE)
    docs = [d for d in yaml.safe_load_all(out) if d]
    assert len(docs) == 2, f"expected exactly two documents, got {len(docs)}:\n{out}"
    for doc in docs:
        assert doc["kind"] == "HTTPProxy", f"unexpected kind:\n{out}"

    return {
        doc["metadata"]["name"]: {
            route["conditions"][0]["prefix"]: route for route in doc["spec"]["routes"]
        }
        for doc in docs
    }


def retry_conditions(route: dict) -> list[str]:
    """The route's rendered `retryOn` list, or [] when it carries no policy.

    Since Issue b.7mz both proxies render TWO different retry policies --
    the streaming one and the catch-all's -- so the interesting question
    stopped being "does this route have a retryPolicy" and became "which
    one". The set-valued scope tests key on the conditions through
    this helper rather than branching on key presence at each call site.
    """
    # `or []` rather than a two-arg get default: a route that renders
    # `retryOn:` with no items under it parses to None, not a missing key,
    # so the default would never fire and every caller's `in` / `&` would
    # raise TypeError instead of failing the assertion it was written to
    # make. An emptied retryOn is a real render the callers pin against.
    return route.get(RETRY_POLICY_KEY, {}).get(RETRY_ON_KEY) or []
