# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How the settings load from the environment and YAML, and the consume path's
settings: their defaults, environment and bounds.
"""

import importlib

import pytest
from pydantic import ValidationError

from app.config import settings


def test_sets_settings_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_GRPC_PORT", "gp")
    monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENDPOINT", "pe")
    monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_TTL_SECONDS", "10")
    importlib.reload(settings)

    assert settings.settings.grpc_port == "gp"
    assert settings.settings.permissions_ttl_seconds == 10


def test_sets_storage_permissions_endpoints_from_yaml():
    assert settings.settings.storage_permissions_endpoints == ["ep_1", "ep_2"]


def test_sets_event_permissions_from_yaml():
    event_permissions = settings.settings.event_permissions
    assert event_permissions[0].event_type == "event-type-1"
    assert event_permissions[0].action == "read"

    assert event_permissions[1].event_type == "event-type-2"
    assert event_permissions[1].action == "write"


def test_buffered_ttl_seconds_adds_2_seconds_to_non_durable_queue_ttl():
    settings.settings.non_durable_queue_ttl_seconds = 10
    assert settings.settings.buffered_ttl_seconds == 12


class TestConsumerLivenessPollSeconds:
    """
    The idle-poll interval that bounds how long a stream can stay open
    after its AMQP consumer dies (issue b.9gj).

    It replaced ``consumer_timeout_ms``, which was passed as a
    ``basic.consume`` argument the broker silently ignores. The
    acknowledgement timeout it purported to set is now applied through
    the chart's queue-policy hook instead, so a settings field by that
    name must NOT come back -- ``test_consumer_timeout_ms_is_gone``
    pins that.
    """

    def test_has_default_poll_interval(self):
        assert settings.settings.consumer_liveness_poll_seconds == 15.0

    def test_sets_poll_interval_from_env(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_CONSUMER_LIVENESS_POLL_SECONDS", "2.5")
        importlib.reload(settings)

        assert settings.settings.consumer_liveness_poll_seconds == 2.5

    def test_rejects_sub_second_poll_interval(self, monkeypatch):
        # Sub-second polling spins the consume loop for no gain: the
        # conditions it detects are broker-timescale events.
        monkeypatch.setenv("OMNI_EVENTS_CONSUMER_LIVENESS_POLL_SECONDS", "0.5")

        with pytest.raises(ValidationError, match="consumer_liveness_poll_seconds"):
            importlib.reload(settings)

    def test_accepts_the_smallest_permitted_poll_interval(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_CONSUMER_LIVENESS_POLL_SECONDS", "1")
        importlib.reload(settings)

        assert settings.settings.consumer_liveness_poll_seconds == 1.0

    def test_consumer_timeout_ms_is_gone(self):
        # The removed field was inert: RabbitMQ accepts the consumer
        # acknowledgement timeout only as a queue argument, a policy key,
        # or in the server config -- never as a basic.consume argument.
        assert not hasattr(settings.settings, "consumer_timeout_ms")


def test_has_default_readiness_min_available_channels():
    """
    The readiness reserve keeps its NAME (and its OMNI_EVENTS_ env var)
    by deliberate choice while its UNIT changed to non-durable STREAM
    slots: an env var with no matching field is neither read nor
    rejected by pydantic-settings, so a rename would silently ignore a
    tuned deployment's configured value - do not "correct" the name to
    match the new unit. The default is now 80 stream slots, sized against
    the 800-stream packing product this release ships (100 pool_size x 8
    client_limit): a 10% reserve leaving 720 usable slots for the scaling
    signal.

    The DECLARED default is asserted rather than the resolved value: a
    developer's local (untracked) .env commonly sets this var, and
    load_dotenv() re-seeds it on every settings reload, so a resolved
    value assertion would be green in CI and red on that machine.
    """
    field = settings.Settings.model_fields["readiness_min_available_channels"]
    assert field.default == 80


def test_sets_readiness_min_available_channels_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_READINESS_MIN_AVAILABLE_CHANNELS", "5")
    importlib.reload(settings)

    assert settings.settings.readiness_min_available_channels == 5


class TestReadinessMinAvailableChannelsUnit:
    """
    The reserve's unit is part of its contract: it is subtracted from the
    non-durable pool's STREAM capacity, and equals a channel count only
    at channel_client_limit=1. The field's description carries that unit
    so it is assertable here (and visible to operators), rather than
    living only in a source comment.
    """

    def test_description_names_the_stream_unit(self):
        field = settings.Settings.model_fields["readiness_min_available_channels"]
        assert "stream slots" in field.description

    def test_description_disclaims_the_channel_unit(self):
        field = settings.Settings.model_fields["readiness_min_available_channels"]
        assert "not channels" in field.description


class TestReadinessMinAvailableChannelsBound:
    """
    The reserve is bounded ge=0. Zero is meaningful ("unready only at
    real exhaustion"); a negative reserve would keep a pod ready past
    exhaustion. The bound must be exercised through the ENV var, not a
    constructor kwarg: settings_customise_sources drops init_settings,
    so Settings(readiness_min_available_channels=-1) silently yields the
    default instead of raising.
    """

    def test_rejects_negative_reserve(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_READINESS_MIN_AVAILABLE_CHANNELS", "-1")

        with pytest.raises(ValidationError, match="readiness_min_available_channels"):
            importlib.reload(settings)

    def test_accepts_zero_reserve(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_READINESS_MIN_AVAILABLE_CHANNELS", "0")
        importlib.reload(settings)

        assert settings.settings.readiness_min_available_channels == 0


def test_has_default_dead_letter_exchange_name():
    assert settings.settings.dead_letter_exchange_name == "events.dlx"


def test_has_default_dead_letter_queue_name():
    assert settings.settings.dead_letter_queue_name == "events.dlq"


def test_has_default_dead_letter_routing_key():
    assert settings.settings.dead_letter_routing_key == "dead-letter"


def test_has_default_dead_letter_queue_message_ttl_ms():
    assert settings.settings.dead_letter_queue_message_ttl_ms == 1209600000


def test_has_default_dead_letter_queue_max_length():
    assert settings.settings.dead_letter_queue_max_length == 1000000


def test_sets_dead_letter_exchange_name_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_EXCHANGE_NAME", "custom.dlx")
    importlib.reload(settings)

    assert settings.settings.dead_letter_exchange_name == "custom.dlx"


def test_sets_dead_letter_queue_name_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_QUEUE_NAME", "custom.dlq")
    importlib.reload(settings)

    assert settings.settings.dead_letter_queue_name == "custom.dlq"


def test_sets_dead_letter_routing_key_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_ROUTING_KEY", "custom-dl")
    importlib.reload(settings)

    assert settings.settings.dead_letter_routing_key == "custom-dl"


def test_has_default_dead_letter_browse_prefetch_count():
    assert settings.settings.dead_letter_browse_prefetch_count == 10


def test_sets_dead_letter_browse_prefetch_count_from_env(monkeypatch):
    monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_BROWSE_PREFETCH_COUNT", "3")
    importlib.reload(settings)

    assert settings.settings.dead_letter_browse_prefetch_count == 3


class TestDeadLetterBounds:
    """The DLQ bound fields forbid the silently-destructive zero value (ge=1)."""

    def test_rejects_zero_browse_prefetch_count(self, monkeypatch):
        # A prefetch of 0 means "unlimited" to set_qos, defeating the bound.
        monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_BROWSE_PREFETCH_COUNT", "0")
        with pytest.raises(ValueError):
            importlib.reload(settings)

    def test_rejects_zero_queue_message_ttl_ms(self, monkeypatch):
        # A zero TTL would never expire (or silently discard) dead-letters.
        monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_QUEUE_MESSAGE_TTL_MS", "0")
        with pytest.raises(ValueError):
            importlib.reload(settings)

    def test_rejects_zero_queue_max_length(self, monkeypatch):
        # A zero max-length would silently discard every dead-letter.
        monkeypatch.setenv("OMNI_EVENTS_DEAD_LETTER_QUEUE_MAX_LENGTH", "0")
        with pytest.raises(ValueError):
            importlib.reload(settings)


# The largest prefetch-count AMQP basic.qos can carry (a 16-bit field).
AMQP_MAX_PREFETCH = 65535


@pytest.mark.parametrize(
    "env, field",
    [
        (
            "OMNI_EVENTS_DURABLE_CONSUMER_PREFETCH_COUNT",
            "durable_consumer_prefetch_count",
        ),
        (
            "OMNI_EVENTS_DEAD_LETTER_BROWSE_PREFETCH_COUNT",
            "dead_letter_browse_prefetch_count",
        ),
    ],
)
class TestServicePrefetchUpperBound:
    """
    Both service-owned prefetches are capped at 65535, so a larger value fails
    at startup naming the field instead of failing every set_qos at runtime.
    Settings are built from the ENV var: settings_customise_sources drops
    init_settings, so a constructor kwarg would silently yield the default.
    """

    def test_accepts_the_amqp_maximum(self, monkeypatch, env, field):
        monkeypatch.setenv(env, str(AMQP_MAX_PREFETCH))

        assert getattr(settings.Settings(), field) == AMQP_MAX_PREFETCH

    def test_rejects_one_above_the_amqp_maximum(self, monkeypatch, env, field):
        monkeypatch.setenv(env, str(AMQP_MAX_PREFETCH + 1))

        with pytest.raises(ValidationError, match=field):
            settings.Settings()


# (env var, field, smallest accepted value, value just below it).
TIMER_LOWER_BOUNDS = [
    # 0 (ack at the next flush) is meaningful; a negative delay is refused.
    pytest.param(
        "OMNI_EVENTS_SERVER_ACK_DELAY_SECONDS",
        "server_ack_delay_seconds",
        "0",
        "-0.1",
        id="server_ack_delay_seconds",
    ),
    # 0 (no debounce) is meaningful; a negative debounce is refused.
    pytest.param(
        "OMNI_EVENTS_UNAUTHORIZED_RECHECK_SECONDS",
        "unauthorized_recheck_seconds",
        "0",
        "-1",
        id="unauthorized_recheck_seconds",
    ),
    # 0 would expire every vanished path at once, turning off the
    # carry-forward, so the smallest window is 1.
    pytest.param(
        "OMNI_EVENTS_PREVIOUSLY_VISIBLE_PATHS_TTL_SECONDS",
        "previously_visible_paths_ttl_seconds",
        "1",
        "0",
        id="previously_visible_paths_ttl_seconds",
    ),
]


@pytest.mark.parametrize("env, field, accepted, rejected", TIMER_LOWER_BOUNDS)
class TestTimerLowerBound:
    """
    Each timer accepts its smallest meaningful value and refuses the one below
    it at startup, naming the field. Settings are built from the ENV var, as in
    TestServicePrefetchUpperBound.
    """

    def test_accepts_the_smallest_meaningful_value(
        self, monkeypatch, env, field, accepted, rejected
    ):
        monkeypatch.setenv(env, accepted)

        assert getattr(settings.Settings(), field) == float(accepted)

    def test_rejects_the_value_below_it(
        self, monkeypatch, env, field, accepted, rejected
    ):
        monkeypatch.setenv(env, rejected)

        with pytest.raises(ValidationError, match=field):
            settings.Settings()
