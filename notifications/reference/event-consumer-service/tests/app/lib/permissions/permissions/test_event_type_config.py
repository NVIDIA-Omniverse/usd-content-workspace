# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_DELETED,
    STORAGE_EVENTS,
)

from app.config.event_permission import EventPermission
from app.config import settings as _settings_module
from app.lib.permissions import permissions
from app.lib.permissions.permissions import authorization_event_type
from tests.app.lib.permissions.permissions.samples import (
    COLLIDER_EVENT_TYPE,
    CONFIGURED_EVENT_TYPE,
    CONFIGURED_EVENT_TYPE_VARIANT,
    SHIFTED_EVENT_TYPE,
    SHIFTED_RESOURCE,
    SHIFTED_RESOURCE_ID,
    STORAGE_TYPE_VARIANTS,
    event_types_of,
)

#: A resource for the routing keys the pinning tests compare.
ROUTED_RESOURCE = "/projects/scene.usd"

#: A configured type with a ``k``, and a spelling of it with the Kelvin sign
#: (U+212A), which ``str.lower`` turns into ``k``: routing's rule is not
#: ASCII-only, so neither is the helper's.
KELVIN_CONFIGURED_TYPE = "omni.kit.event"
KELVIN_VARIANT = "OMNI.\N{KELVIN SIGN}IT.EVENT"

#: Spellings routing treats as the type they spell, each with that type.
ROUTED_VARIANTS = STORAGE_TYPE_VARIANTS + [
    pytest.param("..OMNI.storage.Created..", STORAGE_CREATED, id="dots-and-case"),
    pytest.param(KELVIN_VARIANT, KELVIN_CONFIGURED_TYPE, id="kelvin-sign"),
]

#: The same spellings, without the type each spells.
ROUTED_VARIANT_SPELLINGS = event_types_of(ROUTED_VARIANTS)

#: Types routing keys apart from ``STORAGE_CREATED``, though they look close.
ROUTING_NEAR_MISSES = [
    pytest.param("omni..storage.created", id="inner-double-dot"),
    pytest.param("omni.storage.created.extra", id="extension"),
    pytest.param("omni.storage_created", id="joined-parts"),
    pytest.param(" omni.storage.created", id="leading-space"),
]


@pytest.fixture
def kelvin_configured_type(mocker):
    mocker.patch.object(
        _settings_module.settings,
        "event_permissions",
        [EventPermission(event_type=KELVIN_CONFIGURED_TYPE, action="kit-action")],
    )


class TestAuthorizationEventType:
    @pytest.mark.parametrize("variant, event_type", ROUTED_VARIANTS)
    def test_names_the_type_the_variant_spells(
        self, kelvin_configured_type, variant, event_type
    ):
        assert authorization_event_type(variant) == event_type

    @pytest.mark.parametrize("variant", ROUTED_VARIANT_SPELLINGS)
    def test_routing_routes_the_variant_as_the_type_it_names(
        self, kelvin_configured_type, variant
    ):
        # With the test above, which shows the helper respells each variant,
        # this pins the helper's copy of routing's spelling rule against the
        # installed notification_common: a drift in routing's rule fails here.
        assert routing.routing_key(variant, ROUTED_RESOURCE) == routing.routing_key(
            authorization_event_type(variant), ROUTED_RESOURCE
        )

    @pytest.mark.parametrize("variant", ROUTED_VARIANT_SPELLINGS)
    def test_is_idempotent(self, kelvin_configured_type, variant):
        once = authorization_event_type(variant)

        assert authorization_event_type(once) == once

    @pytest.mark.parametrize("event_type", STORAGE_EVENTS)
    def test_returns_a_storage_type_as_itself(self, event_type):
        assert authorization_event_type(event_type) == event_type

    @pytest.mark.parametrize("event_type", ROUTING_NEAR_MISSES)
    def test_routing_keeps_the_near_miss_apart(self, event_type):
        # Precondition for the test below.
        assert routing.routing_key(event_type, ROUTED_RESOURCE) != (
            routing.routing_key(STORAGE_CREATED, ROUTED_RESOURCE)
        )

    @pytest.mark.parametrize("event_type", ROUTING_NEAR_MISSES)
    def test_leaves_a_type_routing_keeps_apart_unchanged(self, event_type):
        assert authorization_event_type(event_type) == event_type

    def test_leaves_an_unknown_type_in_its_own_spelling(self):
        # Not lowercased: only a type that names a storage or configured
        # type is respelled.
        assert authorization_event_type("Some.Other.Type") == "Some.Other.Type"

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(None, id="none"),
            pytest.param("", id="empty"),
            pytest.param(b"OMNI.STORAGE.CREATED", id="bytes"),
            pytest.param([STORAGE_CREATED], id="list"),
        ],
    )
    def test_passes_a_value_that_is_not_a_non_empty_str_through(self, value):
        assert authorization_event_type(value) is value

    def test_names_a_configured_entry_as_it_is_written(self, mocker):
        mocker.patch.object(
            _settings_module.settings,
            "event_permissions",
            [EventPermission(event_type="Configured.Event", action="act")],
        )

        assert authorization_event_type(CONFIGURED_EVENT_TYPE) == "Configured.Event"

    def test_names_the_first_of_two_entries_differing_only_in_spelling(self, mocker):
        mocker.patch.object(
            _settings_module.settings,
            "event_permissions",
            [
                EventPermission(event_type="Configured.Event", action="first"),
                EventPermission(event_type=CONFIGURED_EVENT_TYPE, action="second"),
            ],
        )

        assert authorization_event_type(CONFIGURED_EVENT_TYPE) == "Configured.Event"

    def test_a_storage_type_beats_a_configured_entry_that_spells_it(self, mocker):
        mocker.patch.object(
            _settings_module.settings,
            "event_permissions",
            [EventPermission(event_type="OMNI.STORAGE.CREATED", action="custom")],
        )

        assert authorization_event_type("OMNI.STORAGE.CREATED") == STORAGE_CREATED

    def test_sees_an_entry_configured_after_an_earlier_call(self, mocker):
        mocker.patch.object(_settings_module.settings, "event_permissions", [])
        authorization_event_type(CONFIGURED_EVENT_TYPE_VARIANT)
        mocker.patch.object(
            _settings_module.settings,
            "event_permissions",
            [EventPermission(event_type=CONFIGURED_EVENT_TYPE, action="act")],
        )

        assert (
            authorization_event_type(CONFIGURED_EVENT_TYPE_VARIANT)
            == CONFIGURED_EVENT_TYPE
        )

    class TestRoutingIntruders:
        """
        Types that route to a storage type's bindings without spelling it are
        out of this helper's scope: it names them as themselves. These tell
        the spelling rule apart from comparing routing encodings, and each runs
        under ``intruder_hash_length``, at which the intruders do route so.
        """

        def test_the_hash_collider_routes_as_the_storage_type(
            self, intruder_hash_length
        ):
            # Precondition for the test below.
            assert routing.routing_key(COLLIDER_EVENT_TYPE, ROUTED_RESOURCE) == (
                routing.routing_key(STORAGE_CREATED, ROUTED_RESOURCE)
            )

        def test_leaves_the_hash_collider_unchanged(self, intruder_hash_length):
            assert authorization_event_type(COLLIDER_EVENT_TYPE) == (
                COLLIDER_EVENT_TYPE
            )

        def test_the_boundary_shift_routes_as_the_storage_type(
            self, intruder_hash_length
        ):
            # Precondition for the test below.
            assert routing.routing_key(SHIFTED_EVENT_TYPE, SHIFTED_RESOURCE_ID) == (
                routing.routing_key(STORAGE_CREATED, SHIFTED_RESOURCE)
            )

        def test_leaves_the_boundary_shifted_type_unchanged(self, intruder_hash_length):
            assert authorization_event_type(SHIFTED_EVENT_TYPE) == SHIFTED_EVENT_TYPE


#: A configured type no storage type spells.
THUMBNAIL_CREATED = "thumbnail.created"


def _configured(*event_types: str) -> list[EventPermission]:
    """One configured event permission per type, in order."""
    return [
        EventPermission(event_type=event_type, action=f"action-{index}")
        for index, event_type in enumerate(event_types)
    ]


def _storage_line(index: int, event_type: str, storage_type: str) -> str:
    return (
        f"Configured event permission event_permissions[{index}] "
        f"(event_type={event_type!r}) has no effect: it names the storage event "
        f"type {storage_type}, which is authorized by the storage permissions, "
        "never by a configured event permission"
    )


def _earlier_line(
    index: int, event_type: str, earlier: int, earlier_event_type: str
) -> str:
    return (
        f"Configured event permission event_permissions[{index}] "
        f"(event_type={event_type!r}) has no effect: it names the same event type "
        f"as event_permissions[{earlier}] (event_type={earlier_event_type!r}), "
        "and only the first matching entry applies"
    )


class TestWarnShadowedEventPermissions:
    """
    The startup warning for configured event permissions that
    ``authorization_event_type`` can never select. The lines are the
    contract: operators read them to find a dead entry.
    """

    @pytest.fixture
    def configure(self, mocker):
        def _configure(*event_types: str) -> None:
            mocker.patch.object(
                _settings_module.settings,
                "event_permissions",
                _configured(*event_types),
            )

        return _configure

    @pytest.fixture
    def warnings_logged(self, caplog):
        """Run the check, then return the WARNING messages it logged, in order."""

        def _run() -> list[str]:
            permissions.warn_shadowed_event_permissions()
            return [
                record.getMessage()
                for record in caplog.records
                if record.name == permissions.logger.name
                and record.levelno == logging.WARNING
            ]

        return _run

    @pytest.mark.parametrize(
        "event_type, storage_type",
        [
            pytest.param(STORAGE_CREATED, STORAGE_CREATED, id="as_written"),
            pytest.param("OMNI.STORAGE.CREATED", STORAGE_CREATED, id="upper_cased"),
            pytest.param(
                f".{STORAGE_DIR_DELETED}.", STORAGE_DIR_DELETED, id="dot_wrapped"
            ),
        ],
    )
    def test_names_an_entry_that_spells_a_storage_type(
        self, configure, warnings_logged, event_type, storage_type
    ):
        configure(THUMBNAIL_CREATED, event_type)

        assert warnings_logged() == [_storage_line(1, event_type, storage_type)]

    @pytest.mark.parametrize(
        "event_type",
        [
            pytest.param(THUMBNAIL_CREATED, id="as_written"),
            pytest.param("Thumbnail.Created", id="title_cased"),
            pytest.param(f".{THUMBNAIL_CREATED}.", id="dot_wrapped"),
        ],
    )
    def test_names_an_entry_that_spells_an_earlier_entrys_type(
        self, configure, warnings_logged, event_type
    ):
        configure(THUMBNAIL_CREATED, event_type)

        assert warnings_logged() == [_earlier_line(1, event_type, 0, THUMBNAIL_CREATED)]

    def test_names_each_storage_spelled_entry_only_as_a_storage_type(
        self, configure, warnings_logged
    ):
        # Neither is reported as shadowed by the other: both have the
        # storage reason, which is why they have no effect.
        configure(STORAGE_CREATED, "OMNI.STORAGE.CREATED")

        assert warnings_logged() == [
            _storage_line(0, STORAGE_CREATED, STORAGE_CREATED),
            _storage_line(1, "OMNI.STORAGE.CREATED", STORAGE_CREATED),
        ]

    def test_names_every_later_entry_against_the_first(
        self, configure, warnings_logged
    ):
        configure(THUMBNAIL_CREATED, "Thumbnail.Created", "THUMBNAIL.CREATED")

        assert warnings_logged() == [
            _earlier_line(1, "Thumbnail.Created", 0, THUMBNAIL_CREATED),
            _earlier_line(2, "THUMBNAIL.CREATED", 0, THUMBNAIL_CREATED),
        ]

    def test_names_only_the_shadowed_entries_of_a_mixed_config(
        self, configure, warnings_logged
    ):
        configure(
            THUMBNAIL_CREATED,
            STORAGE_DELETED,
            "thumbnail.deleted",
            ".Thumbnail.Created",
        )

        assert warnings_logged() == [
            _storage_line(1, STORAGE_DELETED, STORAGE_DELETED),
            _earlier_line(3, ".Thumbnail.Created", 0, THUMBNAIL_CREATED),
        ]

    @pytest.mark.parametrize(
        "event_types",
        [
            pytest.param((), id="empty"),
            pytest.param((THUMBNAIL_CREATED,), id="one-entry"),
            pytest.param(
                (THUMBNAIL_CREATED, "thumbnail.deleted", "omni.storage"),
                id="distinct-types",
            ),
        ],
    )
    def test_logs_nothing_for_a_clean_config(
        self, configure, warnings_logged, event_types
    ):
        configure(*event_types)

        assert warnings_logged() == []

    def test_leaves_the_configured_permissions_unchanged(
        self, configure, warnings_logged
    ):
        # It reports a dead entry and refuses nothing.
        configure(THUMBNAIL_CREATED, STORAGE_CREATED, "Thumbnail.Created")

        warnings_logged()

        assert _settings_module.settings.event_permissions == _configured(
            THUMBNAIL_CREATED, STORAGE_CREATED, "Thumbnail.Created"
        )
