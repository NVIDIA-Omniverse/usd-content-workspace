# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq.channel_pool import (
    ChannelPool,
    ChannelPoolConfig,
    DurableChannelPoolConfig,
)

# Each per-pool config property and the global setting it falls back to.
CONFIG_PROPERTY_TO_SETTING = [
    ("pool_size", "rabbitmq_channel_pool_size"),
    ("min_size", "rabbitmq_channel_pool_min_size"),
    ("client_limit", "rabbitmq_channel_client_limit"),
    ("prefetch_count", "rabbitmq_channel_prefetch_count"),
    ("wait_ms", "rabbitmq_channel_wait_ms"),
]


class TestChannelPoolConfig:
    """Test the ChannelPoolConfig per-pool configuration object."""

    @pytest.mark.parametrize("prop, setting", CONFIG_PROPERTY_TO_SETTING)
    def test_unset_value_resolves_to_the_global_setting(self, prop, setting):
        config = ChannelPoolConfig()

        assert getattr(config, prop) == getattr(common_settings, setting)

    @pytest.mark.parametrize("prop, setting", CONFIG_PROPERTY_TO_SETTING)
    def test_unset_value_is_bound_late(self, prop, setting):
        """A global changed after construction is still picked up."""
        config = ChannelPoolConfig()

        setattr(common_settings, setting, 77)

        assert getattr(config, prop) == 77

    @pytest.mark.parametrize("prop, setting", CONFIG_PROPERTY_TO_SETTING)
    def test_explicit_value_wins_over_a_later_global_change(self, prop, setting):
        config = ChannelPoolConfig(**{prop: 7})

        setattr(common_settings, setting, 77)

        assert getattr(config, prop) == 7

    def test_sibling_of_an_explicit_value_still_follows_the_global(self):
        """One explicit field does not freeze the rest of the instance."""
        config = ChannelPoolConfig(pool_size=7)

        common_settings.rabbitmq_channel_client_limit = 77

        assert config.client_limit == 77

    @pytest.mark.parametrize("prop, setting", CONFIG_PROPERTY_TO_SETTING)
    def test_explicit_zero_wins_over_the_global(self, prop, setting):
        """An explicit 0 is a value, not an absent value."""
        config = ChannelPoolConfig(**{prop: 0})

        assert getattr(config, prop) == 0

    # overflow_enabled is deliberately absent from CONFIG_PROPERTY_TO_SETTING:
    # the shared parametrizations set the global to 77 and construct with 7 / 0,
    # neither of which means anything for a bool carried by a global-only
    # property. It gets these standalone tests instead.

    @pytest.mark.parametrize("enabled", [True, False])
    def test_overflow_enabled_resolves_to_the_global_setting(self, enabled):
        common_settings.rabbitmq_channel_overflow_enabled = enabled

        assert ChannelPoolConfig().overflow_enabled is enabled

    def test_overflow_enabled_is_bound_late(self):
        """A global flipped after construction is still picked up."""
        config = ChannelPoolConfig()

        common_settings.rabbitmq_channel_overflow_enabled = False

        assert config.overflow_enabled is False

    def test_overflow_enabled_has_no_per_pool_constructor_field(self):
        """
        Global-only by design.

        There is no constructor parameter and no backing field, so a pool can
        never pin its own overflow behavior away from the process global.
        """
        with pytest.raises(TypeError):
            ChannelPoolConfig(overflow_enabled=False)


# Each durable per-pool config property and the durable global it falls back to.
DURABLE_CONFIG_PROPERTY_TO_SETTING = [
    ("pool_size", "rabbitmq_durable_channel_pool_size"),
    ("min_size", "rabbitmq_durable_channel_pool_min_size"),
    ("client_limit", "rabbitmq_durable_channel_client_limit"),
    ("prefetch_count", "rabbitmq_durable_channel_prefetch_count"),
    ("wait_ms", "rabbitmq_durable_channel_wait_ms"),
]


class TestDurableChannelPoolConfig:
    """
    Test the DurableChannelPoolConfig per-pool configuration object.

    Same contract as ChannelPoolConfig, except that every unset value follows
    the durable rabbitmq_durable_channel_* global rather than the non-durable
    rabbitmq_channel_* one that reset_settings pins to its own test values.
    """

    @pytest.mark.parametrize("prop, setting", DURABLE_CONFIG_PROPERTY_TO_SETTING)
    def test_unset_value_resolves_to_the_durable_global_setting(self, prop, setting):
        config = DurableChannelPoolConfig()

        assert getattr(config, prop) == getattr(common_settings, setting)

    @pytest.mark.parametrize("prop, setting", DURABLE_CONFIG_PROPERTY_TO_SETTING)
    def test_unset_value_ignores_the_non_durable_global(self, prop, setting):
        """The durable config never reads the non-durable rabbitmq_channel_*."""
        non_durable_setting = setting.replace("_durable", "")
        setattr(common_settings, non_durable_setting, 8)
        config = DurableChannelPoolConfig()

        assert getattr(config, prop) == getattr(common_settings, setting)

    def test_client_limit_stays_exclusive_when_the_non_durable_limit_packs(self):
        """The headline isolation case: packing non-durable never packs durable."""
        # 8 is now the SHIPPED non-durable client_limit, so this is the
        # production isolation case, not a hypothetical one (the reset_settings
        # baseline pins the global to 1 first, so this is still a real mutation).
        common_settings.rabbitmq_channel_client_limit = 8

        assert DurableChannelPoolConfig().client_limit == 1

    # overflow_enabled is deliberately absent from
    # DURABLE_CONFIG_PROPERTY_TO_SETTING: test_unset_value_ignores_the_non_
    # durable_global derives a durable setting name by string surgery, and there
    # is no rabbitmq_durable_channel_overflow_enabled to derive.

    def test_overflow_stays_off_when_the_non_durable_global_is_on(self):
        """The durable pool never joins the overflow band."""
        common_settings.rabbitmq_channel_overflow_enabled = True

        assert DurableChannelPoolConfig().overflow_enabled is False

    def test_overflow_cannot_be_turned_on_per_pool(self):
        """No constructor field, so no durable pool can opt itself in."""
        with pytest.raises(TypeError):
            DurableChannelPoolConfig(overflow_enabled=True)

    @pytest.mark.parametrize("prop, setting", DURABLE_CONFIG_PROPERTY_TO_SETTING)
    def test_unset_value_is_bound_late(self, prop, setting):
        """A durable global changed after construction is still picked up."""
        config = DurableChannelPoolConfig()

        setattr(common_settings, setting, 77)

        assert getattr(config, prop) == 77

    @pytest.mark.parametrize("prop, setting", DURABLE_CONFIG_PROPERTY_TO_SETTING)
    def test_explicit_value_wins_over_a_later_durable_global_change(
        self, prop, setting
    ):
        config = DurableChannelPoolConfig(**{prop: 7})

        setattr(common_settings, setting, 77)

        assert getattr(config, prop) == 7

    def test_sibling_of_an_explicit_value_still_follows_the_durable_global(self):
        """One explicit field does not freeze the rest of the instance."""
        config = DurableChannelPoolConfig(pool_size=7)

        common_settings.rabbitmq_durable_channel_client_limit = 77

        assert config.client_limit == 77

    @pytest.mark.parametrize("prop, setting", DURABLE_CONFIG_PROPERTY_TO_SETTING)
    def test_explicit_zero_wins_over_the_durable_global(self, prop, setting):
        """An explicit 0 is a value, not an absent value."""
        config = DurableChannelPoolConfig(**{prop: 0})

        assert getattr(config, prop) == 0

    @pytest.mark.asyncio
    async def test_pool_opens_no_channels_at_the_default_durable_min_size(
        self, mock_connection_with_factory
    ):
        """The durable pool stays cold until a durable checkout needs a channel."""
        pool = ChannelPool(mock_connection_with_factory, DurableChannelPoolConfig())

        await pool.initialize()

        mock_connection_with_factory.channel.assert_not_called()
