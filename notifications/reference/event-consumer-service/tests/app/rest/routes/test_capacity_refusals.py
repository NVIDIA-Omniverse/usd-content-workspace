# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Which REST routes each capacity surface refuses, the 503 they answer with, and
the memory-cap and shed tiers that refuse REST streams.
"""

import pytest

from app.config import settings as _settings_module
from app.lib.rabbitmq import capacity_guard, rabbitmq_connector
from app.lib.rabbitmq.capacity_guard import CapacityGuard
from app.rest.route_common import CHANNEL_POOL_EXHAUSTED_RESPONSE
from app.rest.rest_server import rest_server
from notification_common.errors.errors import ChannelNotAvailableError
from tests.app.rest.routes.rest_calls import (
    AUTH_HEADER,
    DURABLE_ROUTE_REQUESTS,
    HEALTH_PATH,
    METRICS_PATH,
    NON_DURABLE_STREAM_PATH,
    request_create_durable_queue,
    request_non_durable_stream,
)


class CapacitySurfaceContract:
    """
    Assertions shared by both saturation directions.

    Deliberately not named ``Test*`` so pytest does not collect it on its
    own: the two scenario classes below inherit it, so every test here runs
    once per surface. Each scenario supplies an autouse ``_saturated``
    fixture (which surface rejects), ``rejected_request`` (a call that
    surface must turn away) and ``rejected_route`` (that call's OpenAPI
    coordinates).
    """

    #: Callable taking the test client and issuing the rejected request.
    rejected_request = None

    #: OpenAPI (path, method) of ``rejected_request``, for the documented
    #: 503 response.
    rejected_route = None

    def test_rejected_request_returns_503(self, client):
        assert self.rejected_request(client).status_code == 503

    def test_rejection_body_reports_channel_pool_exhaustion(self, client):
        """
        The 503 body carries the guard's client-facing message.

        ``ChannelNotAvailableError`` propagates to the shared error-handling
        middleware, which renders ``{"detail": <user_message>}``. The
        retry-with-backoff guidance is *not* in that body -- the service
        publishes it in the OpenAPI 503 description instead, which is why
        the test below pins it there rather than here.
        """
        response = self.rejected_request(client)

        assert response.json()["detail"] == ChannelNotAvailableError().user_message

    def test_rejected_route_documents_retry_with_backoff(self):
        """The 503 a client can actually receive is the documented one."""
        path, method = self.rejected_route
        operation = rest_server.openapi()["paths"][path][method]
        description = operation["responses"]["503"]["description"]

        assert description == CHANNEL_POOL_EXHAUSTED_RESPONSE[503]["description"]
        # The guidance a client acts on, spelled out so a rewrite that drops
        # the backoff advice fails here and not only in review.
        assert "retry the request with exponential backoff" in description

    def test_health_not_affected(self, client):
        response = client.get(HEALTH_PATH)

        assert response.status_code == 200

    def test_metrics_not_affected(
        self, client, mocker, patch_pool_stats, make_pool_stats_by_pool
    ):
        """The autoscaler feed keeps serving while the guard rejects clients."""
        mocker.patch.object(
            _settings_module.settings,
            "readiness_min_available_channels",
            0,
        )
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable={"max_client_capacity": 100},
                non_durable_clients=100,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        assert response.json()["utilization_percent"] == 100


class TestCapacityGuardNonDurableSaturated(CapacitySurfaceContract):
    """
    Non-durable admission refuses: only ``GET /events/stream`` is refused.

    The refusal here is a ``raise_if_at_capacity`` side effect keyed on
    ``durable_pool``, so what this class pins is which SURFACE the
    non-durable admission path gates -- not which tier did the refusing.
    "The pool is saturated" is no longer the right noun for it: non-durable
    admission is three-tier (a report-only pool-capacity target, the
    re-routable shed threshold inside the overflow band, and the
    memory-safe stream cap as the hard bound), and any of the outer two can
    produce this 503. Those tier semantics are pinned against the real
    guard in ``TestStreamMemoryCapRestShed`` and
    ``TestRestStreamsAreUnconditionallyReRoutable`` below.

    The durable routes gate on the durable pool, so a refusing non-durable
    path must not turn a durable client away -- durable consumers no longer
    share the non-durable pool's admission slots.
    """

    rejected_request = staticmethod(request_non_durable_stream)
    rejected_route = ("/api/v1beta/events/stream", "get")

    @pytest.fixture(autouse=True)
    def _saturated(self, capacity_guard_rejections, stub_gated_route_bodies):
        capacity_guard_rejections(non_durable_rejects=True)

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_durable_routes_still_admitted(self, client, make_request):
        assert make_request(client).status_code == 200


class TestCapacityGuardDurableExhausted(CapacitySurfaceContract):
    """
    Durable admission refuses: the four durable routes are refused.

    Like the class above this is driven by a ``raise_if_at_capacity`` side
    effect, so it pins the surface split rather than a tier. Durable
    admission does stay single-tier -- gated on the durable pool's own
    stream budget, with no overflow band, no shed threshold and no cap --
    but ``GET /events/stream`` gates on the three-tier non-durable path and
    must keep admitting clients while durable admission refuses.
    """

    rejected_request = staticmethod(request_create_durable_queue)
    rejected_route = ("/api/v1beta/queues/durable", "post")

    @pytest.fixture(autouse=True)
    def _saturated(self, capacity_guard_rejections, stub_gated_route_bodies):
        capacity_guard_rejections(durable_rejects=True)

    @pytest.mark.parametrize(
        "make_request",
        DURABLE_ROUTE_REQUESTS.values(),
        ids=list(DURABLE_ROUTE_REQUESTS),
    )
    def test_durable_routes_return_503(self, client, make_request):
        assert make_request(client).status_code == 503

    def test_non_durable_stream_still_admitted(self, client):
        assert request_non_durable_stream(client).status_code == 200


class TestStreamMemoryCapRestShed:
    """
    The REST row of PRD AC-7: a stream shed by the memory-safe cap 503s.

    The rest of AC-7 is discharged at the RPC level in
    ``tests/integration_tests/grpc/test_memory_safe_stream_cap.py``; REST
    needs only this row because both surfaces call the same
    ``capacity_guard`` and raise the same ``ChannelNotAvailableError``.
    What REST adds is the retry guidance in prose: the 503 description a
    client reads is published in the OpenAPI document, already pinned for
    this exact route by
    ``CapacitySurfaceContract.test_rejected_route_documents_retry_with_backoff``
    above, so it is not re-asserted here.

    Unlike the classes above this drives the REAL guard rather than a
    ``side_effect``: the pool has 100 stream slots and holds 5, so only
    the configured cap of 5 can reject. Overriding the autouse
    ``non_binding_stream_memory_cap`` fixture with a binding cap is the
    opt-in that conftest documents.
    """

    STREAM_CAP = 5

    @pytest.fixture(autouse=True)
    def _pod_at_the_stream_cap(self, mocker, patch_pool_stats, make_pool_stats_by_pool):
        mocker.patch.object(
            _settings_module.settings,
            "max_non_durable_streams_per_pod",
            self.STREAM_CAP,
        )
        patch_pool_stats(make_pool_stats_by_pool(non_durable_clients=self.STREAM_CAP))
        # The suite-wide patch of raise_if_at_capacity stays in place and
        # relays into production admission logic, bound to a guard reading
        # the connector patched just above.
        capacity_guard.raise_if_at_capacity.side_effect = CapacityGuard(
            connector=rabbitmq_connector
        ).raise_if_at_capacity

    def test_stream_at_the_cap_returns_503(self, client):
        assert request_non_durable_stream(client).status_code == 503

    def test_shed_body_reports_channel_pool_exhaustion(self, client):
        response = request_non_durable_stream(client)

        assert response.json()["detail"] == ChannelNotAvailableError().user_message

    def test_durable_route_is_not_shed_by_the_cap(
        self, client, stub_gated_route_bodies
    ):
        # The cap bounds non-durable fan-out only, so the durable pool's
        # own budget still admits -- asserted on a real 200 rather than on
        # "not 503", which a 500 from an unstubbed handler would satisfy.
        assert request_create_durable_queue(client).status_code == 200


#: The stamp Envoy sets on the requests it forwards. REST never reads it;
#: it is sent here only to prove that sending it changes nothing.
PROXY_STAMPED_HEADER = {**AUTH_HEADER, "X-Via-Proxy": "true"}


def request_non_durable_stream_via_proxy(client):
    """Issue the non-durable stream request carrying the proxy stamp."""
    return client.get(NON_DURABLE_STREAM_PATH, headers=PROXY_STAMPED_HEADER)


class TestRestStreamsAreUnconditionallyReRoutable:
    """
    REST/SSE streams are re-routable by class, never by header (SR-3.7).

    ``check_non_durable_capacity`` passes ``re_routable=True`` as a
    literal. It deliberately does NOT read the ``X-Via-Proxy`` stamp the
    gRPC path keys on, and the reason is a chart fact: the HTTPProxy
    stamps exactly one route, the gRPC ``ConsumeNonDurableEvents``
    (``helm/event-consumer-service/templates/http-proxy.yaml:124``). No
    REST route is stamped, so a header-presence test on this surface would
    read False on every request and misclassify every REST stream as
    PINNED -- admitting it into the band that FR-12 reserves for streams
    scale-out cannot rescue. The classification is correct on its own
    terms too: every REST request is routed afresh and an SSE reconnect
    re-routes by construction, so no REST stream is pinned to this pod.

    Making the gRPC and REST paths "symmetric" by keying REST on the
    header is therefore a plausible-looking regression, which is what the
    stamped row below exists to catch: it is the same request as the
    unstamped one and must get the same 503, not a redundant repeat of it.

    Like ``TestStreamMemoryCapRestShed`` this drives the REAL guard. The
    geometry is conftest opt-in pattern (c): the root
    ``non_binding_stream_memory_cap`` fixture stays in place, so the hard
    bound is 1,000,000 and cannot answer any row here, while
    ``max_re_routable_streams_per_pod`` is patched to 120 -- above the
    default pool's ``max_client_capacity`` of 100, so the clamp leaves it
    alone and the shed line lands genuinely inside the overflow band. A
    pod holding 120 streams is thus past the shed line but nowhere near
    the cap, and every 503 below is the shed tier's doing alone.
    """

    #: Streams held by the pod when the shed tier must refuse. Above the
    #: default pool capacity (100) and far below the non-binding cap.
    SHED_THRESHOLD = 120

    @pytest.fixture(autouse=True)
    def _shed_threshold_inside_the_overflow_band(self, mocker):
        mocker.patch.object(
            _settings_module.settings,
            "max_re_routable_streams_per_pod",
            self.SHED_THRESHOLD,
        )

    @pytest.fixture
    def pod_holding(self, patch_pool_stats, make_pool_stats_by_pool):
        """
        Return a callable putting the non-durable pool at ``streams``
        clients and relaying the suite-wide ``raise_if_at_capacity`` patch
        into production admission logic, bound to a guard that reads the
        connector patched here.
        """

        def _hold(streams):
            patch_pool_stats(make_pool_stats_by_pool(non_durable_clients=streams))
            capacity_guard.raise_if_at_capacity.side_effect = CapacityGuard(
                connector=rabbitmq_connector
            ).raise_if_at_capacity

        return _hold

    def test_unstamped_stream_at_the_shed_threshold_is_shed(self, client, pod_holding):
        """Nothing stamped this request and it is still shed."""
        pod_holding(self.SHED_THRESHOLD)

        assert request_non_durable_stream(client).status_code == 503

    def test_stamped_stream_at_the_shed_threshold_is_shed(self, client, pod_holding):
        """The same request carrying the stamp gets the same answer."""
        pod_holding(self.SHED_THRESHOLD)

        assert request_non_durable_stream_via_proxy(client).status_code == 503

    def test_unstamped_stream_below_the_shed_threshold_is_admitted(
        self, client, pod_holding, stub_gated_route_bodies
    ):
        # Anti-vacuity: one stream below the line the surface admits, so
        # the 503s above are the threshold's doing and not a blanket
        # refusal of REST streams. Asserted on a real 200 rather than on
        # "not 503", per the precedent above.
        pod_holding(self.SHED_THRESHOLD - 1)

        assert request_non_durable_stream(client).status_code == 200

    def test_stamped_stream_below_the_shed_threshold_is_admitted(
        self, client, pod_holding, stub_gated_route_bodies
    ):
        # The stamped row needs its own anti-vacuity partner: without it,
        # an implementation that simply refused any request carrying
        # X-Via-Proxy would satisfy every other row here.
        pod_holding(self.SHED_THRESHOLD - 1)

        assert request_non_durable_stream_via_proxy(client).status_code == 200

    def test_durable_route_is_admitted_at_the_shed_threshold(
        self, client, pod_holding, stub_gated_route_bodies
    ):
        # The shed tier lives on the non-durable path only; durable
        # admission is single-tier on its own pool, which is idle here.
        pod_holding(self.SHED_THRESHOLD)

        assert request_create_durable_queue(client).status_code == 200
