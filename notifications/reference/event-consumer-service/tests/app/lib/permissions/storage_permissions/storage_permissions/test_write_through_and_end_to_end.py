# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import urllib.parse
from typing import Callable, NamedTuple

import pytest
import pytest_asyncio
from notification_common.http_client.http_client import http_client

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import directory_contents as dc_module
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents

from app.lib.permissions.storage_permissions.storage_permissions import (
    can_access_deleted_event,
    can_access_created_event,
    can_access_dir_created_event,
    can_access_dir_deleted_event,
    initialize,
)
from tests.fixtures.cache_scope import CACHE_SCOPE, CACHE_SCOPE_KEY
from tests.fixtures.dropped_storage_events import (
    UNAUTHORIZED_LISTING_MESSAGE,
    opens_with,
)
from tests.fixtures.mock_filter_group import filter_group
from tests.fixtures.mock_http_response import MockHttpResponse
from tests.fixtures.storage_listing_bodies import AZURE_EMPTY_LISTING_BODY

# --------------------------------------------------------------------------
# Per-mutation write-through Op enqueue (Bee oo / Epic .nd)
# --------------------------------------------------------------------------


#: What the writer hands the Op builders: the cache-scope key.
SCOPE_KEY = CACHE_SCOPE_KEY
DIR_PATH = "/parent/dir/"


class _FakeWriter:
    """
    Minimal stand-in matching the CacheWriter shape used by
    DirectoryContents mutators: ``scope_key`` + sync ``enqueue``.
    Records every Op for later assertions.
    """

    def __init__(self, scope_key: str = SCOPE_KEY) -> None:
        self.scope_key = scope_key
        self.ops: list[object] = []

    def enqueue(self, op: object) -> None:
        self.ops.append(op)


@pytest.fixture
def writer():
    return _FakeWriter()


@pytest.fixture
def patch_writer_for_op(mocker, writer):
    mocker.patch.object(dc_module, "writer_for_op", return_value=writer)
    return writer


@pytest.fixture
def dir_contents_with_path():
    """
    DirectoryContents with a real ``dir_path`` so mutators emit Ops.
    Authorized + populated to mirror a freshly populated cache entry.
    """
    return DirectoryContents(
        file_paths=["test-address", "other-file"],
        folder_paths=["test-folder"],
        dir_path=DIR_PATH,
    )


@pytest.mark.asyncio
class TestCanAccessDeletedEventOpEnqueue:
    async def test_enqueues_one_remove_file_op_when_path_in_resource_paths(
        self, rabbitmq_message, dir_contents_with_path, patch_writer_for_op, mocker
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=dir_contents_with_path,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert patch_writer_for_op.ops == [
            redis_cache.remove_file(
                scope_key=SCOPE_KEY, dir_path=DIR_PATH, path="test-address"
            )
        ]

    async def test_no_op_when_unauthorized_for_parent(
        self,
        rabbitmq_message,
        unauthorized_dir_contents,
        patch_writer_for_op,
        mocker,
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=unauthorized_dir_contents,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert patch_writer_for_op.ops == []

    async def test_no_remove_file_op_on_consume_previously_visible_path_hit(
        self, rabbitmq_message, dir_contents_with_path, patch_writer_for_op, mocker
    ):
        # The path is NOT in resource_paths but IS in
        # previously_visible_paths — the consume() path runs and emits a
        # del_prev Op (engineer's `.uu` contract), not a remove_file.
        dir_contents_with_path.resource_paths = set()
        dir_contents_with_path.previously_visible_paths = {
            "test-address": float("inf"),
        }
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=dir_contents_with_path,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert all(
            not isinstance(op, redis_cache.remove_file)
            for op in patch_writer_for_op.ops
        )
        # Sanity: the consume branch's del_prev Op did emit.
        assert any(
            isinstance(op, redis_cache.del_prev) for op in patch_writer_for_op.ops
        )

    async def test_no_op_when_path_not_found_in_any_set(
        self, rabbitmq_message, authorized_dir_contents, patch_writer_for_op, mocker
    ):
        # Authorized parent, empty resource_paths, no previously-visible
        # path matching test-address.
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=authorized_dir_contents,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert patch_writer_for_op.ops == []


@pytest.mark.asyncio
class TestHotPathNoRedisAwait:
    """
    The auth-check hot path must never await a Redis call directly. The
    write-through pipeline runs in a separate background drainer task;
    enqueue is sync. We assert no awaits land on redis_client during
    can_access_*_event execution.
    """

    @pytest.fixture
    def redis_spy(self, mocker):
        from notification_common.redis import redis_client

        spy_client = mocker.AsyncMock()
        mocker.patch.object(redis_client, "redis_client", spy_client)
        return spy_client

    async def test_can_access_deleted_event_path_in_resource_paths(
        self,
        rabbitmq_message,
        dir_contents_with_path,
        patch_writer_for_op,
        redis_spy,
        mocker,
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=dir_contents_with_path,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert redis_spy.await_count == 0
        # writer.enqueue was hit (sync, no await).
        assert len(patch_writer_for_op.ops) == 1

    async def test_can_access_deleted_event_unauthorized(
        self,
        rabbitmq_message,
        unauthorized_dir_contents,
        patch_writer_for_op,
        redis_spy,
        mocker,
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=unauthorized_dir_contents,
        )

        await can_access_deleted_event(rabbitmq_message)

        assert redis_spy.await_count == 0

    async def test_can_access_created_event(
        self,
        rabbitmq_message,
        dir_contents_with_path,
        patch_writer_for_op,
        redis_spy,
        mocker,
    ):
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=dir_contents_with_path,
        )

        await can_access_created_event(rabbitmq_message)

        assert redis_spy.await_count == 0

    async def test_can_access_dir_deleted_event(
        self,
        rabbitmq_message,
        dir_contents_with_path,
        patch_writer_for_op,
        redis_spy,
        mocker,
    ):
        # Place the deleted path in folders so the function reaches the
        # remove_folder_path call (its in-memory mutator path).
        dir_contents_with_path.folders.add("test-address")
        mocker.patch.object(
            storage_permissions.cache,
            "get_parent_resource",
            return_value=dir_contents_with_path,
        )
        mocker.patch.object(
            storage_permissions, "_dir_was_not_deleted", return_value=False
        )

        await can_access_dir_deleted_event(rabbitmq_message)

        assert redis_spy.await_count == 0


# --------------------------------------------------------------------------
# The storage API's empty-listing 404, end to end (b.54z)
# --------------------------------------------------------------------------


#: A folder a client starts watching before any file in it lists.
NEW_DIR = "/tenant-x/project/new-folder/"
NEW_FILE = f"{NEW_DIR}file.usd"
SUB_DIR = f"{NEW_DIR}sub"

_LIST_ENDPOINT = "/v1beta/filefolder/list/"


def _event(resource_address: str) -> dict:
    return {"message": {"resource_address": resource_address}}


class _FakeStorageApi:
    """
    Stands in for the HTTP session's ``get`` against the folder-listing
    endpoint. Each folder answers with its queued responses in order, and
    the last one repeats; ``listed`` records every folder listed.
    """

    def __init__(self) -> None:
        self.answers: dict[str, list[MockHttpResponse]] = {}
        self.listed: list[str] = []

    def answer(self, folder, status, body="test-msg", files=(), folders=()):
        listing_json = {
            "sub_resource_addresses": list(files),
            "subfolder_addresses": list(folders),
        }
        response = MockHttpResponse(
            json_response=listing_json, status=status, text=body
        )
        self.answers.setdefault(folder, []).append(response)

    async def get(self, url, headers):
        encoded = url.split(_LIST_ENDPOINT, 1)[1].split("?", 1)[0]
        folder = urllib.parse.unquote(encoded)
        self.listed.append(folder)
        queued = self.answers[folder]
        return queued.pop(0) if len(queued) > 1 else queued[0]


@pytest_asyncio.fixture
async def storage_api(mocker, cache_instance):
    mocker.patch.object(
        _settings_module, "storage_endpoint", return_value="storage-endpoint/"
    )
    await http_client.open()
    fake = _FakeStorageApi()
    mocker.patch.object(http_client.session, "get", side_effect=fake.get)

    yield fake

    await http_client.close()


async def _watch_new_dir():
    """Open the stream's storage cache on ``NEW_DIR``, as a connect does."""
    await initialize(CACHE_SCOPE, [filter_group(resource_id=NEW_DIR)])


@pytest.mark.asyncio
class TestEmptyListingEndToEnd:
    """
    The storage API answers a folder that holds no blobs yet, or whose
    listing lags a write, with a 404 whose detail reads "No elements found".
    It sends that only to a principal that passed the folder's List check,
    so the folder's storage events reach the stream.
    """

    async def test_created_event_in_a_folder_that_listed_empty_is_delivered(
        self, storage_api
    ):
        storage_api.answer(NEW_DIR, 404, AZURE_EMPTY_LISTING_BODY)
        await _watch_new_dir()

        assert await can_access_created_event(_event(NEW_FILE)) is True

    async def test_created_event_in_a_folder_that_listed_empty_lists_it_once(
        self, storage_api
    ):
        storage_api.answer(NEW_DIR, 404, AZURE_EMPTY_LISTING_BODY)
        await _watch_new_dir()

        await can_access_created_event(_event(NEW_FILE))

        assert storage_api.listed == [NEW_DIR]

    async def test_delete_of_the_last_file_is_delivered_after_the_entry_expires(
        self, storage_api, freezer
    ):
        storage_api.answer(NEW_DIR, 200, files=[NEW_FILE])
        storage_api.answer(NEW_DIR, 404, AZURE_EMPTY_LISTING_BODY)
        await _watch_new_dir()
        freezer.tick(_settings_module.settings.permissions_ttl_seconds + 1)

        assert await can_access_deleted_event(_event(NEW_FILE)) is True

    async def test_dir_created_event_for_a_folder_that_lists_empty_is_delivered(
        self, storage_api
    ):
        storage_api.answer(NEW_DIR, 200)
        storage_api.answer(f"{SUB_DIR}/", 404, AZURE_EMPTY_LISTING_BODY)
        await _watch_new_dir()

        assert await can_access_dir_created_event(_event(SUB_DIR)) is True

    async def test_dir_deleted_event_for_a_folder_that_lists_empty_is_delivered(
        self, storage_api
    ):
        storage_api.answer(NEW_DIR, 200, folders=[SUB_DIR])
        storage_api.answer(f"{SUB_DIR}/", 404, AZURE_EMPTY_LISTING_BODY)
        await _watch_new_dir()

        assert await can_access_dir_deleted_event(_event(SUB_DIR)) is True

    async def test_the_recheck_line_counts_the_events_dropped_in_the_window(
        self, storage_api, freezer, caplog
    ):
        # The first event rechecks the 403 initialize() left and opens the
        # window; it and the next two are dropped against that entry. The
        # recheck after the window reports all three.
        storage_api.answer(NEW_DIR, 403)
        await _watch_new_dir()
        await can_access_created_event(_event(NEW_FILE))
        await can_access_created_event(_event(NEW_FILE))
        await can_access_created_event(_event(NEW_FILE))
        freezer.tick(_settings_module.settings.unauthorized_recheck_seconds + 1)
        caplog.clear()

        with caplog.at_level(
            logging.INFO, logger=storage_permissions_cache.logger.name
        ):
            await can_access_created_event(_event(NEW_FILE))

        [record] = [
            r for r in caplog.records if opens_with(r, UNAUTHORIZED_LISTING_MESSAGE)
        ]
        assert record.dropped_events == 3


# --------------------------------------------------------------------------
# Storage paths stay out of the log lines, at every level (b.ezn)
# --------------------------------------------------------------------------


#: A user name, as a storage path can carry one. Finding it anywhere in a log
#: record means the record carries the path, raw or URL-quoted.
SENTINEL_NAME = "sentinel-name"
SENTINEL_DIR = f"/Users/{SENTINEL_NAME}/"
SENTINEL_FILE = f"{SENTINEL_DIR}f.usd"
SENTINEL_SUB_DIR = f"{SENTINEL_DIR}sub"


class _PathScenario(NamedTuple):
    """
    One branch of a storage-event reader that writes a DEBUG line.

    ``answers`` are the storage API's answers, as ``(folder, status,
    files, folders)``; ``reader`` is called with an event for ``resource``;
    ``expected`` is text the branch's line still carries.
    """

    answers: tuple
    reader: Callable
    resource: str
    expected: str


# Each listing that authorizes the folder lists a file in it, so a line that
# wrote a listing out would carry the path.
_LISTED_FILES = (SENTINEL_FILE,)

PATH_SCENARIOS = [
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 403, (), ()),),
            can_access_created_event,
            SENTINEL_FILE,
            "Storage created event skipped: user not authorized for the parent "
            "dir (listing outcome forbidden)",
        ),
        id="created-parent-unauthorized",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 403, (), ()),),
            can_access_deleted_event,
            SENTINEL_FILE,
            "Storage deleted event skipped: user not authorized for the parent "
            "dir (listing outcome forbidden)",
        ),
        id="deleted-parent-unauthorized",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 200, (f"{SENTINEL_DIR}other.usd",), ()),),
            can_access_deleted_event,
            SENTINEL_FILE,
            "Storage deleted event skipped: path not in user's authorized files",
        ),
        id="deleted-not-in-files",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 403, (), ()),),
            can_access_dir_created_event,
            SENTINEL_SUB_DIR,
            "Storage dir created event skipped: user not authorized for the "
            "parent dir (listing outcome forbidden)",
        ),
        id="dir-created-parent-unauthorized",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 200, _LISTED_FILES, (SENTINEL_SUB_DIR,)),),
            can_access_dir_created_event,
            SENTINEL_SUB_DIR,
            "Storage dir created event skipped: user already knows the dir",
        ),
        id="dir-created-already-known",
    ),
    pytest.param(
        _PathScenario(
            (
                (SENTINEL_DIR, 200, _LISTED_FILES, ()),
                (f"{SENTINEL_SUB_DIR}/", 403, (), ()),
            ),
            can_access_dir_created_event,
            SENTINEL_SUB_DIR,
            "Storage dir created event skipped: user may not list the dir",
        ),
        id="dir-created-may-not-list",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 403, (), ()),),
            can_access_dir_deleted_event,
            SENTINEL_SUB_DIR,
            "Storage dir deleted event skipped: user not authorized for the "
            "parent dir (listing outcome forbidden)",
        ),
        id="dir-deleted-parent-unauthorized",
    ),
    pytest.param(
        _PathScenario(
            ((SENTINEL_DIR, 200, _LISTED_FILES, ()),),
            can_access_dir_deleted_event,
            SENTINEL_SUB_DIR,
            "Storage dir deleted event skipped: user hasn't seen the dir so "
            "doesn't need the delete event",
        ),
        id="dir-deleted-not-seen",
    ),
    pytest.param(
        _PathScenario(
            (
                (SENTINEL_DIR, 200, _LISTED_FILES, (SENTINEL_SUB_DIR,)),
                (
                    f"{SENTINEL_SUB_DIR}/",
                    200,
                    (f"{SENTINEL_SUB_DIR}/kept.usd",),
                    (),
                ),
            ),
            can_access_dir_deleted_event,
            SENTINEL_SUB_DIR,
            "Storage dir deleted event skipped: user still has files in the dir "
            "(synthetic delete)",
        ),
        id="dir-deleted-synthetic",
    ),
]


@pytest.mark.asyncio
class TestStorageEventReadersKeepPathsOutOfLogs:
    """
    Every DEBUG line the storage-event readers write, and every line the
    listing they trigger writes, leaves the storage path out: a path can
    carry a user name. The outcome or the count each line reports stays.
    """

    @pytest.fixture
    def debug_records(self, storage_api, caplog):
        """
        Watch ``SENTINEL_DIR``, run ``scenario``'s reader on its event at
        DEBUG, and return every record logged, from any logger.
        """

        async def _run(scenario: _PathScenario) -> list[logging.LogRecord]:
            for folder, status, files, folders in scenario.answers:
                storage_api.answer(folder, status, files=files, folders=folders)
            with caplog.at_level(logging.DEBUG):
                await initialize(CACHE_SCOPE, [filter_group(resource_id=SENTINEL_DIR)])
                await scenario.reader(_event(scenario.resource))
            return caplog.records

        return _run

    @pytest.mark.parametrize("scenario", PATH_SCENARIOS)
    async def test_no_message_carries_the_path(self, scenario, debug_records):
        records = await debug_records(scenario)

        assert not any(SENTINEL_NAME in r.getMessage() for r in records)

    @pytest.mark.parametrize("scenario", PATH_SCENARIOS)
    async def test_no_record_carries_the_path(self, scenario, debug_records):
        records = await debug_records(scenario)

        assert not any(SENTINEL_NAME in str(r.__dict__) for r in records)

    @pytest.mark.parametrize("scenario", PATH_SCENARIOS)
    async def test_the_branch_line_keeps_its_outcome(self, scenario, debug_records):
        records = await debug_records(scenario)

        assert scenario.expected in [r.getMessage() for r in records]
