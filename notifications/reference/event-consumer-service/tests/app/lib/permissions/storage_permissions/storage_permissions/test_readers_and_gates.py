# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib
import logging
import random
import sys
import time
from unittest.mock import AsyncMock

import pytest
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ServerError
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_CREATED,
    STORAGE_DIR_DELETED,
)

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions import (
    can_access_deleted_event,
    can_access_created_event,
    can_access_dir_created_event,
    can_access_dir_deleted_event,
    initialize,
    _can_access_dir,
    _dir_was_not_deleted,
    _ensure_trailing_slash,
    _resource_path,
)
from tests.conftest import reset_env_vars
from tests.fixtures.cache_scope import CACHE_SCOPE
from tests.fixtures.mock_filter_group import filter_group
from tests.app.lib.permissions.storage_permissions.storage_permissions.samples import (
    AUTHORIZED_OUTCOMES,
    UNAUTHORIZED_OUTCOMES,
    listing,
)


@pytest.fixture
def redis_hydrated_unauthorized_dir_contents() -> DirectoryContents:
    """
    An unauthorized entry as Redis hydration builds it. ``from_redis`` skips
    ``__init__``, so the entry has ``outcome`` and ``dropped_events`` only
    because ``from_redis`` sets them itself.
    """
    return DirectoryContents.from_redis(
        authorized=False,
        files=None,
        folders=None,
        expires_at=time.time() + 30,
        prev={},
        dir_path="/parent/dir/",
    )


#: Every reader that checks the event's parent directory first.
PARENT_DIR_READERS = [
    pytest.param(can_access_created_event, id="created"),
    pytest.param(can_access_deleted_event, id="deleted"),
    pytest.param(can_access_dir_created_event, id="dir-created"),
    pytest.param(can_access_dir_deleted_event, id="dir-deleted"),
]

#: Each reader with a spelling of its storage type that routing delivers to
#: that type's bindings, as the event the reader receives is published.
READERS_WITH_PUBLISHED_TYPES = [
    pytest.param(can_access_created_event, STORAGE_CREATED.upper(), id="created"),
    pytest.param(can_access_deleted_event, STORAGE_DELETED.upper(), id="deleted"),
    pytest.param(
        can_access_dir_created_event, STORAGE_DIR_CREATED.upper(), id="dir-created"
    ),
    pytest.param(
        can_access_dir_deleted_event, STORAGE_DIR_DELETED.upper(), id="dir-deleted"
    ),
]

#: Text the unusable values below carry, so a log line that renders one of
#: them can be told from a line that names only its type.
VALUE_MARKER = "unusable-value-marker"

#: Each way an event can name no usable resource address, as the event's
#: fields other than ``event_type``, with how the skip line describes it.
UNUSABLE_ADDRESSES = [
    pytest.param({}, "message: missing", id="no-message"),
    pytest.param({"message": None}, "message: NoneType", id="message-none"),
    pytest.param({"message": [VALUE_MARKER]}, "message: list", id="message-list"),
    pytest.param({"message": VALUE_MARKER}, "message: str", id="message-str"),
    pytest.param({"message": 7}, "message: int", id="message-int"),
    pytest.param({"message": {}}, "resource_address: missing", id="no-address"),
    pytest.param(
        {"message": {"resource_address": None}},
        "resource_address: NoneType",
        id="address-none",
    ),
    pytest.param(
        {"message": {"resource_address": 7}}, "resource_address: int", id="address-int"
    ),
    pytest.param(
        {"message": {"resource_address": True}},
        "resource_address: bool",
        id="address-bool",
    ),
    pytest.param(
        {"message": {"resource_address": [VALUE_MARKER]}},
        "resource_address: list",
        id="address-list",
    ),
    pytest.param(
        {"message": {"resource_address": {VALUE_MARKER: 1}}},
        "resource_address: dict",
        id="address-dict",
    ),
    pytest.param(
        {"message": {"resource_address": ""}},
        "resource_address: empty str",
        id="address-empty",
    ),
]

#: One unusable ``message`` and one unusable ``resource_address``, as the
#: event's fields other than ``event_type``. ``_resource_path`` decides every
#: shape the same way for each reader, and ``TestResourcePath`` covers them
#: all, so the readers are run over these two only.
READER_UNUSABLE_ADDRESSES = [
    pytest.param({"message": None}, id="message-none"),
    pytest.param({"message": {"resource_address": ""}}, id="address-empty"),
]


@pytest.fixture
def storage_permissions_logs(caplog):
    """The records the storage permissions module writes, DEBUG included."""
    with caplog.at_level(logging.DEBUG, logger=storage_permissions.logger.name):
        yield caplog


def _module_records(logs) -> list[logging.LogRecord]:
    return [r for r in logs.records if r.name == storage_permissions.logger.name]


@pytest.mark.asyncio
class TestReadersOnAnEventWithNoUsableAddress:
    """
    With the storage gate on, a reader refuses an event that names no usable
    resource address, before any cache read or storage API call. It does not
    raise: a raise from an authorization check ends the stream and requeues
    the event, so a reconnect would receive it and fail the same way.
    """

    @pytest.fixture
    def get_parent_resource_spy(self, mocker, authorized_dir_contents):
        return mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

    @pytest.mark.parametrize("reader, event_type", READERS_WITH_PUBLISHED_TYPES)
    @pytest.mark.parametrize("fields", READER_UNUSABLE_ADDRESSES)
    async def test_refuses_the_event(
        self, get_parent_resource_spy, reader, event_type, fields
    ):
        assert await reader({"event_type": event_type, **fields}) is False

    @pytest.mark.parametrize("reader, event_type", READERS_WITH_PUBLISHED_TYPES)
    @pytest.mark.parametrize("fields", READER_UNUSABLE_ADDRESSES)
    async def test_does_not_read_the_parent_directory(
        self, get_parent_resource_spy, reader, event_type, fields
    ):
        await reader({"event_type": event_type, **fields})

        get_parent_resource_spy.assert_not_called()

    @pytest.mark.parametrize("reader, event_type", READERS_WITH_PUBLISHED_TYPES)
    @pytest.mark.parametrize("fields", READER_UNUSABLE_ADDRESSES)
    async def test_does_not_call_the_storage_api(
        self, get_parent_resource_spy, mock_direct_fetch, reader, event_type, fields
    ):
        await reader({"event_type": event_type, **fields})

        mock_direct_fetch.assert_not_called()

    @pytest.mark.parametrize("reader, event_type", READERS_WITH_PUBLISHED_TYPES)
    @pytest.mark.parametrize("fields", READER_UNUSABLE_ADDRESSES)
    async def test_writes_one_debug_line(
        self,
        get_parent_resource_spy,
        storage_permissions_logs,
        reader,
        event_type,
        fields,
    ):
        await reader({"event_type": event_type, **fields})

        levels = [r.levelno for r in _module_records(storage_permissions_logs)]
        assert levels == [logging.DEBUG]

    @pytest.mark.parametrize("reader, event_type", READERS_WITH_PUBLISHED_TYPES)
    @pytest.mark.parametrize("fields", READER_UNUSABLE_ADDRESSES)
    async def test_the_line_names_the_published_event_type(
        self,
        get_parent_resource_spy,
        storage_permissions_logs,
        reader,
        event_type,
        fields,
    ):
        await reader({"event_type": event_type, **fields})

        (record,) = _module_records(storage_permissions_logs)
        assert event_type in record.getMessage()


@pytest.mark.asyncio
class TestReadersWhenTheParentListingFails:
    """
    A backend that cannot answer still raises, so the event is requeued and
    decided again once the backend recovers, rather than refused for good.
    """

    @pytest.fixture
    def listing_failure(self, mocker) -> ServerError:
        failure = ServerError("the storage API did not answer")
        mocker.patch.object(
            storage_permissions.cache, "get_parent_resource", side_effect=failure
        )
        return failure

    @pytest.mark.parametrize("reader", PARENT_DIR_READERS)
    async def test_raises_the_failure(self, listing_failure, reader, rabbitmq_message):
        with pytest.raises(ServerError) as exc_info:
            await reader(rabbitmq_message)

        assert exc_info.value is listing_failure


@pytest.mark.asyncio
class TestReadersOnARedisHydratedUnauthorizedEntry:
    @pytest.fixture(autouse=True)
    def hydrated_parent(self, mocker, redis_hydrated_unauthorized_dir_contents):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=redis_hydrated_unauthorized_dir_contents,
        )

    @pytest.mark.parametrize("reader", PARENT_DIR_READERS)
    async def test_drops_the_event(self, reader, rabbitmq_message):
        assert await reader(rabbitmq_message) is False

    @pytest.mark.parametrize("reader", PARENT_DIR_READERS)
    async def test_counts_the_drop(
        self, reader, rabbitmq_message, redis_hydrated_unauthorized_dir_contents
    ):
        await reader(rabbitmq_message)
        assert redis_hydrated_unauthorized_dir_contents.dropped_events == 1


@pytest.mark.asyncio
class TestCanAccessDir:
    @pytest.fixture
    def mock_fetch(self, mocker) -> AsyncMock:
        return mocker.patch.object(
            storage_permissions,
            "fetch_from_storage_api",
            return_value=DirectoryContents(),
        )

    @pytest.mark.parametrize("address", ["address", "address/"])
    async def test_adds_trailing_slash_to_dir_path_if_missing(
        self, mock_fetch, address
    ):
        await _can_access_dir(address)
        mock_fetch.assert_called_once_with("address/", limit_to_one_result=True)

    @pytest.mark.parametrize("outcome", AUTHORIZED_OUTCOMES)
    async def test_true_for_a_listing_that_authorizes(self, mock_fetch, outcome):
        mock_fetch.return_value = listing(outcome)
        assert await _can_access_dir("") is True

    @pytest.mark.parametrize("outcome", UNAUTHORIZED_OUTCOMES)
    async def test_false_for_a_listing_that_does_not_authorize(
        self, mock_fetch, outcome
    ):
        mock_fetch.return_value = listing(outcome)
        assert await _can_access_dir("") is False


@pytest.mark.asyncio
class TestDirWasNotDeleted:
    @pytest.mark.parametrize("address", ["address", "address/"])
    async def test_lists_the_folder_with_a_trailing_slash_and_one_result(
        self, mock_direct_fetch, address
    ):
        mock_direct_fetch.return_value = listing(ListingOutcome.LISTED)
        await _dir_was_not_deleted(address)
        mock_direct_fetch.assert_called_once_with("address/", limit_to_one_result=True)

    async def test_true_only_for_a_200_listing(self, mock_direct_fetch):
        mock_direct_fetch.return_value = listing(ListingOutcome.LISTED)
        assert await _dir_was_not_deleted("") is True

    @pytest.mark.parametrize(
        "outcome", [ListingOutcome.EMPTY_LISTING, *UNAUTHORIZED_OUTCOMES]
    )
    async def test_false_for_any_other_listing(self, mock_direct_fetch, outcome):
        # An empty-listing 404 authorizes the folder (see _can_access_dir) but
        # means it holds no blobs, i.e. it really was deleted.
        mock_direct_fetch.return_value = listing(outcome)
        assert await _dir_was_not_deleted("") is False


class TestEnsureTrailingSlash:
    @pytest.mark.parametrize("original_value", ["value", "value/"])
    def test_adds_trailing_slash_if_missing(self, original_value):
        assert _ensure_trailing_slash(original_value) == "value/"


class TestResourcePath:
    def test_returns_resource_address_from_message(self, rabbitmq_message):
        result = _resource_path(rabbitmq_message)
        assert result == "test-address"

    def test_writes_no_line_for_a_usable_address(
        self, rabbitmq_message, storage_permissions_logs
    ):
        _resource_path(rabbitmq_message)

        assert _module_records(storage_permissions_logs) == []

    @pytest.mark.parametrize("fields, _description", UNUSABLE_ADDRESSES)
    def test_returns_none_when_there_is_no_usable_address(self, fields, _description):
        assert _resource_path({"event_type": STORAGE_CREATED, **fields}) is None

    @pytest.mark.parametrize("fields, description", UNUSABLE_ADDRESSES)
    def test_logs_where_the_unusable_value_is_and_its_type(
        self, storage_permissions_logs, fields, description
    ):
        _resource_path({"event_type": STORAGE_CREATED, **fields})

        assert [r.getMessage() for r in _module_records(storage_permissions_logs)] == [
            f"Storage event skipped: {STORAGE_CREATED} event has no usable "
            f"resource address ({description})"
        ]


@pytest.mark.asyncio
class TestInitialize:
    async def test_calls_init_cache_with_all_storage_resource_filters(self, mocker):
        storage_type_groups = [
            filter_group(filter_count=2),
            filter_group(filter_count=2),
        ]

        non_storage_groups = [
            filter_group(event_type="et"),
            filter_group(event_type="et"),
        ]

        mock_init_cache = mocker.patch.object(
            storage_permissions.cache, "init_cache_for_user"
        )

        filter_groups = storage_type_groups + non_storage_groups
        random.shuffle(filter_groups)

        await storage_permissions.initialize(CACHE_SCOPE, filter_groups)

        mock_init_cache.assert_called_once()
        mock_init_cache_args = mock_init_cache.call_args[0][1]

        assert len(mock_init_cache_args) == 4
        assert storage_type_groups[0].filters[0] in mock_init_cache_args
        assert storage_type_groups[0].filters[1] in mock_init_cache_args
        assert storage_type_groups[1].filters[0] in mock_init_cache_args
        assert storage_type_groups[1].filters[1] in mock_init_cache_args

    async def test_forwards_the_scope_unchanged(self, mocker):
        # The scope is what namespaces every key the cache writes, so it
        # has to reach the cache layer as the caller's own object -- not a
        # queue name re-derived here.
        mock_init_cache = mocker.patch.object(
            storage_permissions.cache, "init_cache_for_user"
        )

        await storage_permissions.initialize(CACHE_SCOPE, [filter_group()])

        assert mock_init_cache.call_args[0][0] is CACHE_SCOPE


# --------------------------------------------------------------------------
# Storage-gate short-circuit (Epic .zi two-gate split)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStoragePermissionsDisabled:
    """
    With the consumer-local ``storage_permissions_enabled`` gate OFF, every
    public reader short-circuits before touching the cache / storage API:
    the ``can_access_*`` readers return ``True`` and ``initialize`` returns
    early. The gate is keyed on the storage gate alone — independent of the
    permission-service gate ``common_settings.permissions_enabled``.
    """

    @pytest.fixture(autouse=True)
    def disable_storage_permissions(self, mocker):
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", False
        )

    @pytest.fixture
    def get_parent_resource_spy(self, mocker):
        return mocker.patch.object(storage_permissions.cache, "get_parent_resource")

    @pytest.fixture
    def fetch_spy(self, mocker):
        return mocker.patch.object(storage_permissions, "fetch_from_storage_api")

    @pytest.fixture
    def init_cache_spy(self, mocker):
        return mocker.patch.object(storage_permissions.cache, "init_cache_for_user")

    async def test_can_access_created_event_returns_true(self, rabbitmq_message):
        assert await can_access_created_event(rabbitmq_message) is True

    async def test_can_access_created_event_skips_cache(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        await can_access_created_event(rabbitmq_message)
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_deleted_event_returns_true(self, rabbitmq_message):
        assert await can_access_deleted_event(rabbitmq_message) is True

    async def test_can_access_deleted_event_skips_cache(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        await can_access_deleted_event(rabbitmq_message)
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_dir_created_event_returns_true(self, rabbitmq_message):
        assert await can_access_dir_created_event(rabbitmq_message) is True

    async def test_can_access_dir_created_event_skips_cache(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        await can_access_dir_created_event(rabbitmq_message)
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_dir_created_event_skips_storage_api(
        self, rabbitmq_message, fetch_spy
    ):
        await can_access_dir_created_event(rabbitmq_message)
        fetch_spy.assert_not_called()

    async def test_can_access_dir_deleted_event_returns_true(self, rabbitmq_message):
        assert await can_access_dir_deleted_event(rabbitmq_message) is True

    async def test_can_access_dir_deleted_event_skips_cache(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        await can_access_dir_deleted_event(rabbitmq_message)
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_dir_deleted_event_skips_storage_api(
        self, rabbitmq_message, fetch_spy
    ):
        await can_access_dir_deleted_event(rabbitmq_message)
        fetch_spy.assert_not_called()

    @pytest.mark.parametrize("reader", PARENT_DIR_READERS)
    async def test_a_reader_allows_an_event_with_no_resource_address(self, reader):
        # The gate is read before the address, so the address is never looked
        # at with the gate off.
        assert await reader({"event_type": STORAGE_CREATED}) is True

    @pytest.mark.parametrize("reader", PARENT_DIR_READERS)
    async def test_a_reader_skips_the_cache_for_an_event_with_no_resource_address(
        self, reader, get_parent_resource_spy
    ):
        await reader({"event_type": STORAGE_CREATED})

        get_parent_resource_spy.assert_not_called()

    async def test_initialize_returns_early(self, init_cache_spy):
        await initialize(CACHE_SCOPE, [filter_group(filter_count=2)])
        init_cache_spy.assert_not_called()


@pytest.mark.asyncio
class TestStorageGateIndependentOfPermissionServiceGate:
    """
    The storage readers key on ``storage_permissions_enabled`` ONLY. Turning
    the permission-service gate (``common_settings.permissions_enabled``) ON
    must NOT re-enable the storage readers while the storage gate is OFF — this
    pins the by-code-path seam from the storage side. Gating these readers on
    ``permissions_enabled`` instead would make these tests fail.
    """

    @pytest.fixture(autouse=True)
    def storage_off_permission_service_on(self, mocker):
        mocker.patch.object(
            _settings_module.settings, "storage_permissions_enabled", False
        )
        mocker.patch.object(common_settings, "permissions_enabled", True)

    @pytest.fixture
    def get_parent_resource_spy(self, mocker):
        return mocker.patch.object(storage_permissions.cache, "get_parent_resource")

    @pytest.fixture
    def init_cache_spy(self, mocker):
        return mocker.patch.object(storage_permissions.cache, "init_cache_for_user")

    async def test_can_access_created_event_still_short_circuits(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        assert await can_access_created_event(rabbitmq_message) is True
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_deleted_event_still_short_circuits(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        assert await can_access_deleted_event(rabbitmq_message) is True
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_dir_created_event_still_short_circuits(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        assert await can_access_dir_created_event(rabbitmq_message) is True
        get_parent_resource_spy.assert_not_called()

    async def test_can_access_dir_deleted_event_still_short_circuits(
        self, rabbitmq_message, get_parent_resource_spy
    ):
        assert await can_access_dir_deleted_event(rabbitmq_message) is True
        get_parent_resource_spy.assert_not_called()

    async def test_initialize_still_returns_early(self, init_cache_spy):
        await initialize(CACHE_SCOPE, [filter_group(filter_count=2)])
        init_cache_spy.assert_not_called()


@pytest.mark.asyncio
class TestStorageGateAfterSettingsReload:
    """
    Config tests reload ``app.config.settings``, which replaces its ``settings``
    instance. The storage readers look the instance up on the module at each
    call, so a patch on the post-reload instance is what they observe.

    Each test pins any older instance an ``app`` module still binds by name to
    the opposite value, so a reader holding one fails whatever the test order
    left in it.
    """

    @pytest.fixture(autouse=True)
    def reloaded_settings(self):
        importlib.reload(_settings_module)
        yield
        reset_env_vars()

    @pytest.fixture
    def storage_gate(self, mocker):
        def _set(enabled: bool):
            live = _settings_module.settings
            for name, module in list(sys.modules.items()):
                if not name.startswith("app."):
                    continue
                for held in list(vars(module).values()):
                    held_type = type(held)
                    if (
                        held is not live
                        and held_type.__module__ == _settings_module.__name__
                        and held_type.__name__ == "Settings"
                    ):
                        mocker.patch.object(
                            held, "storage_permissions_enabled", not enabled
                        )
            mocker.patch.object(live, "storage_permissions_enabled", enabled)

        return _set

    @pytest.fixture
    def get_parent_resource_spy(self, mocker, authorized_dir_contents):
        return mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

    async def test_enabled_gate_reaches_the_cache(
        self, storage_gate, rabbitmq_message, get_parent_resource_spy
    ):
        storage_gate(True)

        await can_access_created_event(rabbitmq_message)

        get_parent_resource_spy.assert_called_once()

    async def test_disabled_gate_short_circuits(
        self, storage_gate, rabbitmq_message, get_parent_resource_spy
    ):
        storage_gate(False)

        await can_access_created_event(rabbitmq_message)

        get_parent_resource_spy.assert_not_called()
