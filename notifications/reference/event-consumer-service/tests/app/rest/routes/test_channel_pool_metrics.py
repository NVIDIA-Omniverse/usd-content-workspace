# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The channel-pool metrics feed the autoscaler reads: its keys, and its usage and
capacity in non-durable stream slots.
"""

import pytest

from app.config import settings as _settings_module
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector
from tests.app.rest.routes.rest_calls import METRICS_PATH, METRICS_RESPONSE_KEYS


class TestChannelPoolMetrics:
    """
    Tests for the channel_pool_metrics endpoint, in non-durable STREAM slots.

    Every number below is keyed to the non-durable pool alone, and its capacity
    is that pool's stream capacity -- ``max_pool_size * channel_client_limit``
    (``notification_common/rabbitmq/channel_pool.py:377``). The sizings are
    built with the ``non_durable_client_limit=`` shorthand rather than
    hand-paired ``channel_client_limit`` / ``max_client_capacity`` values, and
    the expected values are asserted as literals with the derivation spelled
    out, so no test re-implements the endpoint's own formula.
    """

    @pytest.fixture(autouse=True)
    def _no_reserve(self, mocker):
        """Default to zero reserve so basic tests verify core logic."""
        mocker.patch.object(
            _settings_module.settings,
            "readiness_min_available_channels",
            0,
        )

    @pytest.fixture
    def stream_unit_response(
        self, client, mocker, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        A response produced by a non-trivial stream-unit state.

        Client limit 8 with a reserve of 20, so the protocol assertions below
        run on the shipped packing-aware code path rather than on the
        limit-1 special case where streams and channels coincide.
        """
        mocker.patch.object(
            _settings_module.settings,
            "readiness_min_available_channels",
            20,
        )
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=390,
            )
        )

        return client.get(METRICS_PATH)

    def test_client_limit_1_matches_the_pre_packing_values(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        At limit 1 the stream-keyed surface reports exactly what it used to.

        One client per channel means a stream slot *is* a channel, so re-keying
        the surface to stream units must not move a single number at today's
        default sizing. This is the numeric-equivalence pin for that: 100 pool
        x 1 client = 100 stream slots, 75 in use.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=75,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 75
        assert data["channels_in_use"] == 75
        assert data["channels_total"] == 100

    def test_reports_stream_capacity_at_client_limit_8(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        Packing 8 clients per channel multiplies the reported capacity.

        The load-bearing assertion is ``channels_total == 800`` (100 pool x 8
        clients), never 100: capacity must be counted in the same stream unit
        as usage. Any channel-keyed implementation fails here -- one that kept
        a channel-unit capacity against stream-unit usage would report 100%
        utilization at half load and hold the autoscaler at max replicas
        forever, which is the packing-defeats-autoscaling failure this Task
        exists to prevent.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=400,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_in_use"] == 400
        assert data["channels_total"] == 800  # 100 pool x 8 clients
        assert data["utilization_percent"] == 50  # 400 / 800

    def test_reports_stream_capacity_at_client_limit_16(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        The same keying holds at limit 16, well past the pre-packing sizing.

        ``ChannelPoolMetricsResponse`` imposes no *binding* magnitude ceiling on
        either count -- both carry only a non-binding ``le=_INT32_MAX`` sentinel
        (added for the OWASP integer-limit rule) plus ``ge=0`` (pinned in
        ``tests/app/rest/models/test_channel_pool_metrics.py``); the old finite
        ``le=10000`` bound is gone, so any real-world count stays effectively
        unclamped. The status assertion stays because that is the property under
        test: a re-introduced binding bound would reach the autoscaler as a
        non-200 rather than as a wrong number, so a body-only assertion would
        fail with a confusing ``KeyError`` instead of naming the regression.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=16,
                non_durable_clients=800,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_in_use"] == 800
        assert data["channels_total"] == 1600  # 100 pool x 16 clients
        assert data["utilization_percent"] == 50  # 800 / 1600

    def test_response_contains_exactly_the_autoscaler_fields(
        self, stream_unit_response
    ):
        """
        The response shape is the autoscaler's protocol and must not drift.

        The three names stay wrong-by-noun on purpose: they now carry stream
        slots, not channels. The scaler and the service skew during rollout
        (the service ships first; the scaler is retuned in Epic 6), so renaming
        a key here would break the deployed scaler mid-rollout. The rename is
        deferred to ticket ``b.3c9``'s observability work. No rename, no fourth
        field.
        """
        data = stream_unit_response.json()

        assert set(data) == METRICS_RESPONSE_KEYS
        # The pin runs on a real stream-unit body: 100 pool x 8 clients, less
        # a reserve of 20 stream slots.
        assert data["channels_total"] == 780

    def test_response_values_are_json_integers(self, stream_unit_response):
        """
        All three values stay bare JSON integers.

        A unit suffix or a stringified value would be a silent protocol break:
        the autoscaler parses these as numbers.
        """
        data = stream_unit_response.json()

        assert [type(data[key]) for key in sorted(METRICS_RESPONSE_KEYS)] == [
            int,
            int,
            int,
        ]

    def test_ignores_durable_capacity(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        The durable pool's capacity never enters ``channels_total``.

        A durable pool sized to 16 clients per channel (1600 stream slots)
        alongside a non-durable pool at limit 1 still reports 100: not 1600
        (read the wrong pool) and not 1700 (sum the pools). The durable pool
        has its own capacity budget and its own capacity surface, so mixing it
        in here would tell the autoscaler there is non-durable headroom that
        does not exist.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                durable_client_limit=16,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.json()["channels_total"] == 100  # 100 pool x 1 client

    def test_excludes_durable_only_usage(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        Load confined to the durable pool leaves this surface at zero.

        Decided behavior change, not drift: under Task 1's Cross-Task contract
        (``t2.tj2.nm.53``) durable checkouts no longer consume the non-durable
        surface's slots, so 40 durable clients report 0% here. The durable pool
        is governed by its own guard and its own capacity budget; letting its
        usage move the non-durable scaling signal would scale the service on
        load the non-durable pool is not carrying.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=0,
                durable_clients=40,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_in_use"] == 0
        assert data["utilization_percent"] == 0
        assert data["channels_total"] == 100

    def test_excludes_durable_usage_from_a_mixed_load(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        Usage is the non-durable count alone, never the sum across pools.

        50 non-durable plus 25 durable clients reports 50, not 75 -- the
        decided durable-checkout exclusion from Task 1's Cross-Task contract
        (``t2.tj2.nm.53``).
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=50,
                durable_clients=25,
            )
        )

        response = client.get(METRICS_PATH)

        data = response.json()
        assert data["channels_in_use"] == 50
        assert data["utilization_percent"] == 50  # 50 / 100

    def test_handles_zero_capacity(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """A pool reporting no capacity is served, not divided by zero."""
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable={"max_client_capacity": 0},
                non_durable_clients=0,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 0

    def test_handles_missing_stats_fields(self, client, patch_pool_stats):
        """
        An empty per-pool report degrades to zero usage, not an error.

        With no non-durable entry to read, capacity falls to the raw floor of
        1 and reports ``channels_total == 1`` after a zero-reserve subtraction.
        The endpoint never raises: a 500 would drop the pod out of the
        autoscaler's view entirely.
        """
        patch_pool_stats({})

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 0
        assert data["channels_in_use"] == 0
        assert data["channels_total"] == 1

    def test_absent_durable_pool_entry_is_irrelevant(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        A report carrying only the non-durable pool reads exactly the same.

        The connector omits the durable entry until that pool is created. Now
        that this surface keys on the non-durable pool alone, the durable
        entry's presence changes nothing -- these are the same numbers the
        limit-8 table above reports with both pools present.
        """
        both_pools = make_pool_stats_by_pool(
            non_durable_client_limit=8,
            non_durable_clients=400,
        )
        patch_pool_stats(
            {
                RabbitMQConnector.NON_DURABLE_POOL_NAME: both_pools[
                    RabbitMQConnector.NON_DURABLE_POOL_NAME
                ]
            }
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 50
        assert data["channels_in_use"] == 400
        assert data["channels_total"] == 800  # 100 pool x 8 clients

    def test_clamps_negative_client_count_to_zero(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        A negative client count reports as zero usage.

        The pool refuses to decrement a channel's client count below zero (it
        logs a double return instead), so this floor guards the response
        model's ``ge=0`` bound, which would reject a negative gauge as a 500.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=-88,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 0
        assert data["channels_in_use"] == 0
        assert data["channels_total"] == 100

    def test_durable_usage_does_not_offset_a_negative_non_durable_count(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        The clamp is applied to the non-durable count, with nothing summed in.

        -5 non-durable clients alongside 50 durable ones reports 0, not 45:
        the durable count is not part of this surface at all under Task 1's
        Cross-Task contract (``t2.tj2.nm.53``), so there is no sum left for it
        to lift above zero. Decided change, not drift.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=-5,
                durable_clients=50,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.json()["channels_in_use"] == 0

    def test_reports_100_percent_when_streams_exactly_fill_capacity(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """Exactly full is 100%, at a packed sizing: 800 of 100 pool x 8."""
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=800,
            )
        )

        response = client.get(METRICS_PATH)

        data = response.json()
        assert data["utilization_percent"] == 100
        assert data["channels_in_use"] == 800
        assert data["channels_total"] == 800

    def test_beyond_capacity_clamps_utilization_but_not_channels_in_use(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        Overload clamps the ratio but reports the raw stream count.

        ``utilization_percent`` saturates at 100 because it is a percentage,
        while ``channels_in_use`` is deliberately left effectively unclamped
        (its only maximum is the non-binding ``_INT32_MAX`` sentinel) and may
        exceed ``channels_total``: clamping it would hide the size of a real
        overload from the operator-visible gauge. Past capacity the surface
        degrades and never raises -- 900 streams against 800 of capacity is
        still a 200.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=900,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["utilization_percent"] == 100
        assert data["channels_in_use"] == 900
        assert data["channels_total"] == 800  # 100 pool x 8 clients

    def test_serves_an_in_use_count_at_operator_cap_scale(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        An in-use count far past the retired ``le=10000`` bound is still a 200.

        The scenario is an operator who raised the absolute memory cap
        (``max_non_durable_streams_per_pod``) to 20,000 on a pod whose packing
        product is only 100 stream slots: under two-tier admission the overflow
        band admits streams past the scaling threshold up to that cap, so
        ``channels_in_use`` (the pool's ``total_client_count``) legitimately
        reaches 20,000. The field's only maximum is the non-binding
        ``_INT32_MAX`` sentinel (added for the OWASP integer-limit rule), which
        sits far above any operator cap, so 20,000 stays effectively unclamped
        and a 200 -- no finite *binding* bound is safe here, since one would
        make the handler's own ``ChannelPoolMetricsResponse(...)`` raise a
        ``ValidationError`` that ``error_handling_middleware`` maps to a **400**,
        dropping the pod out of the autoscaler's fleet view precisely when it is
        most loaded. Hence the explicit status assertion: such a failure returns
        a response rather than raising, so a body-only test would fail with a
        bare ``KeyError``.

        Derivation: 100 ``max_pool_size`` x 1 client = 100 stream slots of
        capacity, zero reserve, so ``channels_total == 100``;
        ``channels_in_use == 20000`` is reported raw, unclamped to capacity, so
        the operator sees the true size of the overflow; ``utilization_percent``
        saturates at its own surviving ``le=100``.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=20000,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_in_use"] == 20000
        assert data["channels_total"] == 100  # 100 pool x 1 client
        assert data["utilization_percent"] == 100

    def test_serves_a_capacity_at_operator_cap_scale(
        self, client, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        A capacity past the retired bound is a 200 too, by the other route.

        ``channels_total`` reaches cap scale independently of the overflow
        band: it is the pool's ``max_client_capacity``, the
        ``max_pool_size x channel_client_limit`` packing product, and both
        factors are operator-settable ints with no maximum. A pod sized to a
        1,000-channel pool packing 16 clients each carries 16,000 stream slots
        of ordinary, non-overflow capacity -- past the old 10,000 ceiling at
        half load. Status is asserted explicitly for the same reason as above:
        the regression surfaces as a 400 response, not an exception.

        Derivation: 1000 pool x 16 clients = 16,000 stream slots, zero reserve;
        8,000 in use is 8000 * 100 // 16000 = 50%.
        """
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable={"max_pool_size": 1000},
                non_durable_client_limit=16,
                non_durable_clients=8000,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_total"] == 16000  # 1000 pool x 16 clients
        assert data["channels_in_use"] == 8000
        assert data["utilization_percent"] == 50  # 8000 / 16000
