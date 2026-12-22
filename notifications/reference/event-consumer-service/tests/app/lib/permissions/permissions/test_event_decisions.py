# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
from notification_common.config.common_settings import common_settings
from notification_common.permissions.models import Resource
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_DELETED,
    STORAGE_DIR_CREATED,
)

from app.config.event_permission import EventPermission
from app.config import settings as _settings_module
from app.lib.permissions import permissions
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
)
from app.lib.permissions.permissions import (
    can_consume_durable_queue_event,
    can_consume_non_durable_queue_event,
    can_do_something_event_specific,
    permissions_client,
)
from tests.app.lib.permissions.permissions.samples import (
    CONFIGURED_ACTION,
    CONFIGURED_EVENT_TYPE,
    CONFIGURED_EVENT_TYPE_VARIANT,
    DURABLE_ACTION_SPELLINGS,
    NON_DURABLE_STORAGE_READERS,
    READER_SPELLINGS,
    ROUTING_INTRUDER_MESSAGES,
    STORAGE_EVENT_SPELLINGS,
    STORAGE_EVENT_VARIANTS,
)

# Bind the real permissions_client.can at import time. The autouse before_each
# fixture (tests/conftest.py) patches it for every test, so a test that needs
# the genuine permissions_enabled short-circuit path restores the real one.
_real_client_can = permissions_client.can


@pytest.mark.asyncio
class TestCanConsumeDurableQueueEvent:
    @pytest.fixture
    def event_specific_permissions_processor(self, mocker):
        return mocker.patch.object(
            permissions,
            "can_do_something_event_specific",
            return_value="event-specific-results",
        )

    @pytest.fixture
    def client(self, mocker):
        return mocker.patch.object(
            permissions_client, "can", return_value="can_results"
        )

    async def test_returns_true_when_authorization_is_disabled(
        self, mocker, enable_permissions
    ):
        mocker.patch.object(common_settings, "permissions_enabled", False)

        spy = mocker.patch.object(permissions_client, "can", return_value=False)
        result = await can_consume_durable_queue_event({"event_type": STORAGE_CREATED})
        assert result is True
        spy.assert_not_called()

    async def test_storage_branch_unaffected_by_storage_permissions_gate(
        self, mocker, enable_permissions
    ):
        # The durable path goes through permissions_client.can for storage events
        # too, so it is governed by permissions_enabled ONLY. Disabling the
        # storage-API gate must NOT short-circuit the durable storage branch.
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", False
        )

        spy = mocker.patch.object(permissions_client, "can", return_value="can_results")
        result = await can_consume_durable_queue_event({"event_type": STORAGE_CREATED})

        assert result == "can_results"
        spy.assert_called_once_with("consume-all-storage-create-events")

    class TestForNonStorageEvents:
        async def test_calls_can_do_something_event_specific(
            self, event_specific_permissions_processor
        ):
            message = {"event_type": "event-type"}
            res = await can_consume_durable_queue_event(message)
            event_specific_permissions_processor.assert_called_once_with(message)

            assert res == "event-specific-results"

    class TestForStorageEvents:
        # Folder events are authorized by the same actions as file events. A
        # folder event that reached can_do_something_event_specific instead would
        # be refused there, and the consumer would ack it away. Routing delivers
        # a spelling variant of a storage type to that type's bindings, so a
        # variant is checked against the type's action rather than allowed as
        # a type with no permission.
        @pytest.mark.parametrize("event_type, action", DURABLE_ACTION_SPELLINGS)
        async def test_calls_permissions_client(self, client, event_type, action):
            res = await can_consume_durable_queue_event({"event_type": event_type})
            assert res == "can_results"
            client.assert_called_once_with(action)

        @pytest.mark.parametrize("event_type", STORAGE_EVENT_SPELLINGS)
        async def test_doesnt_call_event_type_permissions(
            self, client, event_specific_permissions_processor, event_type
        ):
            await can_consume_durable_queue_event({"event_type": event_type})
            event_specific_permissions_processor.assert_not_called()

        async def test_a_configured_entry_spelling_a_storage_type_is_shadowed(
            self, mocker, client
        ):
            # The storage check decides the event, whatever an entry that
            # spells the storage type would have asked for.
            mocker.patch.object(
                _settings_module.settings,
                "event_permissions",
                [EventPermission(event_type="OMNI.STORAGE.CREATED", action="custom")],
            )
            message = {"event_type": "OMNI.STORAGE.CREATED", "resource_id": "r"}

            await can_consume_durable_queue_event(message)

            client.assert_called_once_with("consume-all-storage-create-events")

    class TestForRoutingIntruders:
        # Types that route to a storage type's bindings without spelling it
        # are decided as their own type, not as the storage type.
        @pytest.mark.parametrize("message", ROUTING_INTRUDER_MESSAGES)
        async def test_decides_the_event_as_its_own_type(
            self, intruder_hash_length, event_specific_permissions_processor, message
        ):
            await can_consume_durable_queue_event(message)

            event_specific_permissions_processor.assert_called_once_with(message)


@pytest.mark.asyncio
class TestCanConsumeNonDurableQueueEvent:
    @pytest.mark.parametrize("event_type", [STORAGE_CREATED, STORAGE_DELETED])
    async def test_storage_branch_short_circuits_when_storage_gate_disabled(
        self, mocker, enable_permissions, event_type
    ):
        # The non-durable storage branches dispatch to the storage-API readers,
        # which are governed by storage_permissions_enabled (NOT
        # permissions_enabled). With permissions_enabled=True but the storage
        # gate off, the reader short-circuits to True without touching the
        # storage cache (the only downstream backend call).
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", False
        )

        cache_spy = mocker.patch.object(
            storage_permissions.cache, "get_parent_resource"
        )
        message = {"event_type": event_type, "message": {"resource_address": "/a/b"}}
        result = await can_consume_non_durable_queue_event(message)

        assert result is True
        cache_spy.assert_not_called()

    async def test_non_storage_branch_governed_by_permissions_enabled(
        self, mocker, enable_permissions
    ):
        # The non-storage tail flows through can_do_something_event_specific ->
        # permissions_client.can, which short-circuits to True on
        # permissions_enabled BEFORE reaching the backend (_cached_can). With a
        # permission configured for the event, an enabled permissions_enabled
        # would hit _cached_can; disabling it must short-circuit. The storage
        # gate being enabled must not keep this path alive.
        mocker.patch.object(common_settings, "permissions_enabled", False)
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", True
        )
        mocker.patch.object(
            permissions,
            "event_permissions_config",
            return_value=EventPermission(event_type="e-t", action="test-action"),
        )
        # Restore the real client.can (conftest mocks it) so the genuine
        # permissions_enabled short-circuit is exercised; spy on the backend.
        mocker.patch.object(permissions_client, "can", _real_client_can)
        backend = mocker.patch.object(permissions_client, "_cached_can")

        result = await can_consume_non_durable_queue_event(
            {"event_type": "non-storage-event", "resource_id": "r"}
        )

        assert result is True
        backend.assert_not_called()

    @pytest.fixture
    def allowing_storage_readers(self, mocker):
        """Every storage reader patched to allow."""
        for _event_type, reader in NON_DURABLE_STORAGE_READERS:
            mocker.patch.object(permissions, reader, return_value=True)

    @pytest.mark.parametrize(
        "event_type, func",
        READER_SPELLINGS
        + [
            pytest.param(
                "non-storage-event", "can_do_something_event_specific", id="other"
            )
        ],
    )
    async def test_calls_correct_func_for_each_event_type(
        self, event_type, func, mocker, enable_permissions
    ):
        # Both gates enabled (autouse enable_permissions) so dispatch reaches the
        # readers rather than short-circuiting. A spelling variant of a storage
        # type goes to that type's reader, which gets the event as published:
        # compared with a fresh dict, so a respelled copy or an in-place
        # respelling fails.
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", True
        )
        spy = mocker.patch.object(permissions, func, return_value="result")
        message = {"event_type": event_type}
        assert await can_consume_non_durable_queue_event(message) == "result"
        spy.assert_called_once_with({"event_type": event_type})

    @pytest.mark.parametrize("event_type, reader", READER_SPELLINGS)
    async def test_the_reader_gets_the_same_message_object(
        self, mocker, event_type, reader
    ):
        spy = mocker.patch.object(permissions, reader, return_value=True)
        message = {"event_type": event_type}

        await can_consume_non_durable_queue_event(message)

        assert spy.call_args.args[0] is message

    @pytest.mark.parametrize("event_type", STORAGE_EVENT_SPELLINGS)
    async def test_storage_events_never_reach_event_specific_permissions(
        self, mocker, allowing_storage_readers, event_type
    ):
        event_specific = mocker.patch.object(
            permissions, "can_do_something_event_specific"
        )

        await can_consume_non_durable_queue_event({"event_type": event_type})

        event_specific.assert_not_called()

    @pytest.fixture
    def allowing_storage_backends(self, mocker):
        """The storage cache and the storage API both allowing any path."""
        allowed = DirectoryContents(file_paths=[], folder_paths=[])
        mocker.patch.object(
            storage_permissions.cache, "get_parent_resource", return_value=allowed
        )
        mocker.patch.object(
            storage_permissions, "fetch_from_storage_api", return_value=allowed
        )

    @pytest.mark.parametrize("event_type", STORAGE_EVENT_SPELLINGS)
    async def test_refuses_a_storage_event_with_no_resource_address(
        self, allowing_storage_backends, event_type
    ):
        # The real readers decide, with the storage backends allowing every
        # path, so the created and dir-created readers refuse it only for the
        # missing address.
        message = {"event_type": event_type, "resource_id": "/folder/scene.usd"}

        assert await can_consume_non_durable_queue_event(message) is False

    class TestForRoutingIntruders:
        # Types that route to a storage type's bindings without spelling it
        # are decided as their own type, not by a storage reader.
        @pytest.mark.parametrize("message", ROUTING_INTRUDER_MESSAGES)
        async def test_decides_the_event_as_its_own_type(
            self, mocker, intruder_hash_length, message
        ):
            event_specific = mocker.patch.object(
                permissions, "can_do_something_event_specific", return_value=True
            )

            await can_consume_non_durable_queue_event(message)

            event_specific.assert_called_once_with(message)


#: A user name, as a storage path used as a resource id can carry one.
SENTINEL_NAME = "sentinel-name"


@pytest.mark.asyncio
class TestCanDoSomethingEventSpecific:
    @pytest.fixture
    def mocked_can(self, mocker):
        return mocker.patch.object(permissions_client, "can")

    @pytest.mark.parametrize(
        "event_type",
        [STORAGE_CREATED, STORAGE_DELETED, STORAGE_DIR_CREATED, STORAGE_DIR_DELETED],
    )
    async def test_skips_storage_events_by_returning_false(self, event_type, mocker):
        mocker.patch.object(permissions, "is_storage_event", return_value=True)
        assert (
            await can_do_something_event_specific({"event_type": event_type}) is False
        )

    async def test_skips_by_returning_true_when_not_configured_for_event_type(self):
        assert (
            await can_do_something_event_specific({"event_type": "unconfigured-type"})
            is True
        )

    class TestWhenPermissionsAreConfiguredForEventType:
        @pytest.fixture(autouse=True)
        def mock_config(self, mocker):
            event_permission = EventPermission(event_type="e-t", action="test-action")
            mocker.patch.object(
                permissions, "event_permissions_config", return_value=event_permission
            )

        async def test_checks_permissions_api(self, mocked_can):
            expected_resource = Resource(type="EventResourceId", id="test-resource-id")
            await can_do_something_event_specific(
                {"event_type": "e-t", "resource_id": expected_resource.id}
            )

            mocked_can.assert_called_once_with(
                "test-action", resource=expected_resource
            )

        @pytest.mark.parametrize("api_result", [True, False])
        async def test_returns_results_of_permissions_api_call(
            self, mocked_can, api_result
        ):
            mocked_can.return_value = api_result
            result = await can_do_something_event_specific(
                {"event_type": "e-t", "resource_id": "test-resource-id"}
            )

            assert result == api_result

        @pytest.fixture
        def denial_records(self, mocked_can, caplog):
            """
            Deny an event whose resource id is a storage path with a user
            name in it, at DEBUG, and return the records logged.
            """

            async def _run():
                mocked_can.return_value = False
                with caplog.at_level(logging.DEBUG, logger=permissions.logger.name):
                    await can_do_something_event_specific(
                        {
                            "event_type": "e-t",
                            "resource_id": f"/Users/{SENTINEL_NAME}/f",
                        }
                    )
                return caplog.records

            return _run

        async def test_denial_line_carries_no_resource_id(self, denial_records):
            # The resource id can be a storage path, which stays out of
            # every log line.
            records = await denial_records()

            assert not any(SENTINEL_NAME in str(r.__dict__) for r in records)

        async def test_denial_line_names_the_action(self, denial_records):
            records = await denial_records()

            assert "Event skipped: user not authorized for action=test-action" in [
                r.getMessage() for r in records
            ]

    @pytest.mark.parametrize("variant", STORAGE_EVENT_VARIANTS)
    async def test_refuses_a_storage_type_spelling_variant(self, mocked_can, variant):
        # Storage events are authorized only by the callers' storage
        # branches, so a variant that reaches this path is refused like the
        # storage type it spells.
        assert await can_do_something_event_specific({"event_type": variant}) is False

    async def test_refuses_a_storage_type_a_configured_entry_spells(
        self, mocker, mocked_can
    ):
        mocker.patch.object(
            _settings_module.settings,
            "event_permissions",
            [EventPermission(event_type="OMNI.STORAGE.CREATED", action="custom")],
        )
        message = {"event_type": "OMNI.STORAGE.CREATED", "resource_id": "r"}

        assert await can_do_something_event_specific(message) is False

    class TestWhenTheEventTypeSpellsAConfiguredType:
        """
        The real configured permissions on the live settings, matched under
        routing's spelling rule, so neither lookup is patched.
        """

        RESOURCE = Resource(type="EventResourceId", id="test-resource-id")

        async def test_a_variant_event_is_checked_with_the_entrys_action(
            self, mocked_can, configured_event_permission
        ):
            await can_do_something_event_specific(
                {
                    "event_type": CONFIGURED_EVENT_TYPE_VARIANT,
                    "resource_id": self.RESOURCE.id,
                }
            )

            mocked_can.assert_called_once_with(
                CONFIGURED_ACTION, resource=self.RESOURCE
            )

        async def test_a_mixed_case_entry_matches_a_lowercase_event(
            self, mocker, mocked_can
        ):
            mocker.patch.object(
                _settings_module.settings,
                "event_permissions",
                [EventPermission(event_type="Configured.Event", action="act")],
            )

            await can_do_something_event_specific(
                {"event_type": CONFIGURED_EVENT_TYPE, "resource_id": self.RESOURCE.id}
            )

            mocked_can.assert_called_once_with("act", resource=self.RESOURCE)

        @pytest.mark.parametrize(
            "event_type", [CONFIGURED_EVENT_TYPE, CONFIGURED_EVENT_TYPE_VARIANT]
        )
        async def test_of_two_entries_differing_only_in_spelling_the_first_applies(
            self, mocker, mocked_can, event_type
        ):
            # Including for an event that spells the second entry exactly.
            mocker.patch.object(
                _settings_module.settings,
                "event_permissions",
                [
                    EventPermission(event_type="Configured.Event", action="first"),
                    EventPermission(
                        event_type=CONFIGURED_EVENT_TYPE_VARIANT, action="second"
                    ),
                ],
            )

            await can_do_something_event_specific(
                {"event_type": event_type, "resource_id": self.RESOURCE.id}
            )

            mocked_can.assert_called_once_with("first", resource=self.RESOURCE)
