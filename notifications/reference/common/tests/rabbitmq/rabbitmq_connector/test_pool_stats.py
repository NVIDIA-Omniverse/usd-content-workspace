# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector


@pytest.fixture
def non_durable_stats():
    """The non-durable pool's stats, distinguishable from the durable pool's."""
    return {"total_client_count": 5}


@pytest.fixture
def durable_stats():
    """The durable pool's stats, distinguishable from the non-durable pool's."""
    return {"total_client_count": 3}


@pytest.fixture
def stats_pools(rabbitmq, mocker, non_durable_stats, durable_stats):
    """
    Both pools set to MagicMocks with distinguishable stats.

    MagicMock, not AsyncMock: pool_stats() is synchronous, and an AsyncMock
    would hand back a coroutine that passes an identity assertion vacuously.
    """
    rabbitmq._channel_pool = mocker.MagicMock()
    rabbitmq._channel_pool.pool_stats.return_value = non_durable_stats
    rabbitmq._durable_channel_pool = mocker.MagicMock()
    rabbitmq._durable_channel_pool.pool_stats.return_value = durable_stats


class TestPoolStats:
    def test_returns_stats_from_channel_pool(self, rabbitmq, mocker):
        mock_pool = mocker.MagicMock()
        mock_pool.pool_stats.return_value = {"total_client_count": 5}
        rabbitmq._channel_pool = mock_pool

        result = rabbitmq.pool_stats()

        assert result == {"total_client_count": 5}
        mock_pool.pool_stats.assert_called_once()

    def test_returns_empty_dict_when_no_pool(self, rabbitmq):
        rabbitmq._channel_pool = None

        result = rabbitmq.pool_stats()

        assert result == {}

    class TestWhenBothPoolsExist:
        def test_reports_the_non_durable_pool(
            self, rabbitmq, stats_pools, non_durable_stats
        ):
            # The flat shape is the compatibility guarantee: capacity
            # surfaces reading it by key keep seeing non-durable capacity.
            assert rabbitmq.pool_stats() == non_durable_stats

        def test_doesnt_read_the_durable_pool(self, rabbitmq, stats_pools):
            rabbitmq.pool_stats()

            # noinspection PyUnresolvedReferences
            rabbitmq._durable_channel_pool.pool_stats.assert_not_called()


class TestPoolStatsByPool:
    def test_pool_names_are_the_documented_keys(self):
        # Asserted once here; every other test references the constants.
        assert (
            RabbitMQConnector.NON_DURABLE_POOL_NAME,
            RabbitMQConnector.DURABLE_POOL_NAME,
        ) == ("non_durable", "durable")

    def test_returns_empty_dict_when_no_pools(self, rabbitmq):
        rabbitmq._channel_pool = None
        rabbitmq._durable_channel_pool = None

        assert rabbitmq.pool_stats_by_pool() == {}

    class TestWhenBothPoolsExist:
        def test_keys_are_exactly_the_two_pool_names(self, rabbitmq, stats_pools):
            assert set(rabbitmq.pool_stats_by_pool()) == {
                RabbitMQConnector.NON_DURABLE_POOL_NAME,
                RabbitMQConnector.DURABLE_POOL_NAME,
            }

        def test_reports_the_non_durable_pools_own_stats(
            self, rabbitmq, stats_pools, non_durable_stats
        ):
            result = rabbitmq.pool_stats_by_pool()

            assert result[RabbitMQConnector.NON_DURABLE_POOL_NAME] == non_durable_stats

        def test_reports_the_durable_pools_own_stats(
            self, rabbitmq, stats_pools, durable_stats
        ):
            result = rabbitmq.pool_stats_by_pool()

            assert result[RabbitMQConnector.DURABLE_POOL_NAME] == durable_stats

        def test_doesnt_aggregate_the_two_pools(
            self, rabbitmq, stats_pools, non_durable_stats, durable_stats
        ):
            # 5 + 3 must appear nowhere: capacity surfaces key on the
            # non-durable pool alone, so a summed value would be a lie.
            summed = (
                non_durable_stats["total_client_count"]
                + durable_stats["total_client_count"]
            )
            reported = [
                value
                for pool_stats in rabbitmq.pool_stats_by_pool().values()
                for value in pool_stats.values()
            ]
            assert summed not in reported

        def test_reads_the_non_durable_pool_once(self, rabbitmq, stats_pools):
            rabbitmq.pool_stats_by_pool()

            # noinspection PyUnresolvedReferences
            rabbitmq._channel_pool.pool_stats.assert_called_once()

        def test_reads_the_durable_pool_once(self, rabbitmq, stats_pools):
            rabbitmq.pool_stats_by_pool()

            # noinspection PyUnresolvedReferences
            rabbitmq._durable_channel_pool.pool_stats.assert_called_once()

        def test_agrees_with_pool_stats(self, rabbitmq, stats_pools):
            by_pool = rabbitmq.pool_stats_by_pool()

            assert (
                by_pool[RabbitMQConnector.NON_DURABLE_POOL_NAME]
                == rabbitmq.pool_stats()
            )

    class TestWhenOnlyTheNonDurablePoolExists:
        @pytest.fixture(autouse=True)
        def one_pool(self, rabbitmq, stats_pools):
            rabbitmq._durable_channel_pool = None

        def test_reports_only_the_present_pool(self, rabbitmq, non_durable_stats):
            assert rabbitmq.pool_stats_by_pool() == {
                RabbitMQConnector.NON_DURABLE_POOL_NAME: non_durable_stats
            }

    class TestWhenOnlyTheDurablePoolExists:
        @pytest.fixture(autouse=True)
        def one_pool(self, rabbitmq, stats_pools):
            rabbitmq._channel_pool = None

        def test_reports_only_the_present_pool(self, rabbitmq, durable_stats):
            assert rabbitmq.pool_stats_by_pool() == {
                RabbitMQConnector.DURABLE_POOL_NAME: durable_stats
            }
