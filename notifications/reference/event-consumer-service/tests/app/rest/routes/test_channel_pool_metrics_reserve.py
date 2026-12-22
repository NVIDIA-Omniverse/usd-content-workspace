# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metrics feed subtracts the readiness reserve from its capacity."""

import pytest

from app.config import settings as _settings_module
from tests.app.rest.routes.rest_calls import METRICS_PATH


class TestChannelPoolMetricsReserve:
    """
    The readiness reserve, subtracted from ``channels_total`` in stream units.

    Subtracting the reserve from a stream capacity is the mixed-units fix: the
    reserve is a count of non-durable STREAM slots, so it is subtracted from
    that pool's stream capacity, not from a channel count and not scaled by the
    packing factor.

    This endpoint and the gRPC readiness servicer read the SAME setting --
    ``readiness_min_available_channels`` -- in that SAME unit
    (``t3.tj2.nm.nv.r7``); no second setting was introduced, and the name is
    kept despite now reading wrong-by-noun. Every test patches the setting
    explicitly: its default value is pinned by Task 2 in
    ``tests/app/config/settings/test_consume_settings.py``, and a developer ``.env`` can move
    the process-global default out from under this file.
    """

    @pytest.fixture
    def reserve(self, mocker):
        """Set the readiness reserve, in non-durable stream slots."""

        def _set(stream_slots):
            mocker.patch.object(
                _settings_module.settings,
                "readiness_min_available_channels",
                stream_slots,
            )

        return _set

    def test_reserve_is_invisible_at_client_limit_1(
        self, client, reserve, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        At limit 1 the reserve arithmetic is byte-for-byte what it always was.

        100 stream slots less a reserve of 10 is 90, exactly as when both were
        read as channels. That equivalence is why the limit-8 and limit-16 rows
        below are the load-bearing ones: no limit-1 test can tell a stream-unit
        reserve from a channel-unit one.
        """
        reserve(10)
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=70,
            )
        )

        response = client.get(METRICS_PATH)

        data = response.json()
        assert data["channels_total"] == 90
        assert data["channels_in_use"] == 70

    def test_subtracts_a_flat_stream_reserve_at_client_limit_8(
        self, client, reserve, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        800 stream slots less a reserve of 20 stream slots is 780.

        The two wrong answers this rejects:

        * ``80`` -- capacity left in channels (100) with the reserve taken off
          it, the mixed-units bug read the other way round.
        * ``640`` -- ``800 - (20 x 8)``, the reserve wrongly scaled by the
          packing factor, which would reserve eight times the headroom the
          operator asked for.

        The pre-Task code already answers 780 here, because the combined view
        sourced capacity from the non-durable entry and the reserve keeps its
        value under the decided option (b). This row is therefore a forward
        regression guard against a future channel-keyed or limit-scaled
        reserve, not a pin on a pre-Task defect.
        """
        reserve(20)
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=390,
            )
        )

        response = client.get(METRICS_PATH)

        data = response.json()
        assert data["channels_total"] == 780  # (100 pool x 8) - 20
        assert data["utilization_percent"] == 50  # 39000 // 780

    def test_subtracts_a_flat_stream_reserve_at_client_limit_16(
        self, client, reserve, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        1600 stream slots less a reserve of 20 stream slots is 1580.

        The utilization discriminates the subtraction as well as the unit:
        39500 // 1580 is 25, while the same load against an un-reserved 1600
        would read 24.
        """
        reserve(20)
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=16,
                non_durable_clients=395,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_total"] == 1580  # (100 pool x 16) - 20
        assert data["utilization_percent"] == 25  # 39500 // 1580

    @pytest.mark.parametrize(
        "client_limit, expected_total",
        [
            (1, 0),  # (100 pool x 1) - 200, floored at 0
            (8, 600),  # (100 pool x 8) - 200
        ],
        ids=["limit_1_exhausted_by_reserve", "limit_8_leaves_600"],
    )
    def test_reserve_is_a_flat_stream_count_not_scaled_by_the_limit(
        self,
        client,
        reserve,
        patch_pool_stats,
        make_pool_stats_by_pool,
        client_limit,
        expected_total,
    ):
        """
        One reserve value means one number of stream slots at every sizing.

        The same reserve of 200 wipes out a limit-1 pool's 100 slots and leaves
        600 of a limit-8 pool's 800. A reserve scaled by the packing factor
        would take 200 x 8 off the limit-8 row and floor it at 0, reporting no
        usable capacity on a pool that has 600 slots free and holding the
        autoscaler at 100% forever.
        """
        reserve(200)
        patch_pool_stats(make_pool_stats_by_pool(non_durable_client_limit=client_limit))

        response = client.get(METRICS_PATH)

        assert response.json()["channels_total"] == expected_total

    def test_channels_total_floors_at_zero_and_the_divisor_at_one(
        self, client, reserve, patch_pool_stats, make_pool_stats_by_pool
    ):
        """
        A reserve past capacity reports no usable capacity, not a negative one.

        ``channels_total`` floors at 0 (the response model rejects a negative),
        the utilization divisor separately floors at 1, and the ratio clamps at
        100 -- so any usage at all against no usable capacity reads as fully
        utilized rather than raising.
        """
        reserve(200)
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=1,
                non_durable_clients=5,
            )
        )

        response = client.get(METRICS_PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["channels_total"] == 0
        assert data["utilization_percent"] == 100

    def test_zero_in_use_with_reserve(
        self, client, reserve, patch_pool_stats, make_pool_stats_by_pool
    ):
        """An idle packed pool reports its reserved capacity at 0% used."""
        reserve(20)
        patch_pool_stats(
            make_pool_stats_by_pool(
                non_durable_client_limit=8,
                non_durable_clients=0,
            )
        )

        response = client.get(METRICS_PATH)

        data = response.json()
        assert data["channels_total"] == 780  # (100 pool x 8) - 20
        assert data["channels_in_use"] == 0
        assert data["utilization_percent"] == 0
