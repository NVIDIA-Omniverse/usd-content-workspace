# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import time

import pytest
from notification_common.http_client.http_client import http_client

from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents
from app.lib.permissions.storage_permissions.storage_cache import StorageCache
from app.lib.queue_names import redact_reconnect_token

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions_cache import (
    _cache_key,
    _fetch_dir_contents,
)

from tests.fixtures.cache_scope import CACHE_SCOPE
from tests.fixtures.dropped_storage_events import (
    UNAUTHORIZED_LISTING_MESSAGE,
    opens_with,
)
from tests.fixtures.mock_http_response import MockHttpResponse
from tests.fixtures.storage_listing_bodies import AZURE_EMPTY_LISTING_BODY

# The queues that hydrate storage permissions are non-durable ones, and a
# non-durable broker name embeds the stream's reconnect token -- the queue's
# identifier. The Redis keys keep the exact name (inside the scope key); the
# log lines must not.
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    CLIENT_DIR,
    SENTINEL_NAME,
    UNAUTHORIZED_ANSWERS,
)


@pytest.mark.asyncio
class TestFetchDirContentsUnauthorizedListingLog:
    """
    A listing that leaves a directory unauthorized is recorded at INFO or
    WARNING, so dropped storage events are visible without DEBUG logging.

    The line carries its values in its message text, because the log
    formatters write no record extras, and as extras too. It names the
    stream by redacted reference and leaves the client's folder path out,
    as every storage-permissions line does at every level.
    """

    @pytest.fixture
    def listing_log_records(self, caplog, storage_answers):
        """Fetch ``CLIENT_DIR`` once and return the unauthorized-listing lines."""

        async def _run(status, body):
            storage_answers(status, body)
            with caplog.at_level(
                logging.DEBUG, logger=storage_permissions_cache.logger.name
            ):
                await _fetch_dir_contents(CLIENT_DIR)
            return [
                r for r in caplog.records if opens_with(r, UNAUTHORIZED_LISTING_MESSAGE)
            ]

        return _run

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_is_emitted_once_per_unauthorized_fetch(
        self, status, body, level, outcome, listing_log_records
    ):
        assert len(await listing_log_records(status, body)) == 1

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_level_follows_the_outcome(
        self, status, body, level, outcome, listing_log_records
    ):
        [record] = await listing_log_records(status, body)

        assert record.levelno == level

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_carries_the_storage_status(
        self, status, body, level, outcome, listing_log_records
    ):
        [record] = await listing_log_records(status, body)

        assert record.storage_status == status

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_carries_the_listing_outcome(
        self, status, body, level, outcome, listing_log_records
    ):
        [record] = await listing_log_records(status, body)

        assert record.listing_outcome == outcome

    @pytest.mark.parametrize(
        "status, body",
        [
            pytest.param(200, "test-msg", id="listed"),
            pytest.param(404, AZURE_EMPTY_LISTING_BODY, id="empty-listing"),
        ],
    )
    async def test_is_not_emitted_for_an_authorized_listing(
        self, status, body, listing_log_records
    ):
        assert await listing_log_records(status, body) == []

    async def test_carries_the_redacted_queue_reference(self, listing_log_records):
        [record] = await listing_log_records(403, "test-msg")

        assert record.queue_ref == redact_reconnect_token(RECONNECT_TOKEN)

    @pytest.mark.parametrize("status, body, level, outcome", UNAUTHORIZED_ANSWERS)
    async def test_message_carries_its_values(
        self, status, body, level, outcome, unauthorized_entry, listing_log_records
    ):
        unauthorized_entry.dropped_events = 4

        [record] = await listing_log_records(status, body)

        assert record.getMessage().endswith(
            f"(queue_ref={redact_reconnect_token(RECONNECT_TOKEN)}, "
            f"storage_status={status}, listing_outcome={outcome}, dropped_events=4)"
        )

    async def test_does_not_carry_the_token(self, listing_log_records):
        [record] = await listing_log_records(403, "test-msg")

        assert RECONNECT_TOKEN not in str(record.__dict__)

    async def test_does_not_name_the_directory(self, listing_log_records):
        [record] = await listing_log_records(403, "test-msg")

        assert CLIENT_DIR not in str(record.__dict__)

    async def test_reports_no_drops_without_a_replaced_entry(self, listing_log_records):
        [record] = await listing_log_records(403, "test-msg")

        assert record.dropped_events == 0

    async def test_reports_the_drops_against_the_replaced_entry(
        self, unauthorized_entry, listing_log_records
    ):
        unauthorized_entry.dropped_events = 4

        [record] = await listing_log_records(403, "test-msg")

        assert record.dropped_events == 4

    @staticmethod
    def _redis_built_unauthorized_entry(expires_at):
        """An unauthorized entry built the way Redis hydration builds it."""
        return DirectoryContents.from_redis(
            authorized=False,
            files=None,
            folders=None,
            expires_at=expires_at,
            prev={},
            dir_path=CLIENT_DIR,
        )

    async def test_reports_the_drops_against_a_replaced_entry_built_from_redis(
        self, cache_instance, listing_log_records
    ):
        # from_redis skips __init__, so the count exists only if from_redis
        # sets it. Incremented as the readers do, so a missing count fails
        # here rather than being created by the test.
        entry = self._redis_built_unauthorized_entry(expires_at=time.time() - 1)
        entry.dropped_events += 2
        cache_instance[_cache_key(CLIENT_DIR)] = entry

        [record] = await listing_log_records(403, "test-msg")

        assert record.dropped_events == 2

    async def test_is_not_emitted_when_redis_hydrates_an_unauthorized_entry(
        self, mock_hydrate, listing_log_records
    ):
        mock_hydrate.return_value = self._redis_built_unauthorized_entry(
            expires_at=time.time() + 30
        )

        assert await listing_log_records(403, "test-msg") == []


#: A folder whose path carries ``SENTINEL_NAME``, and a listing of it whose
#: every entry does too.
SENTINEL_DIR = f"/Users/{SENTINEL_NAME}/"
SENTINEL_LISTING = {
    "sub_resource_addresses": [f"{SENTINEL_DIR}a.usd", f"{SENTINEL_DIR}b.usd"],
    "subfolder_addresses": [f"{SENTINEL_DIR}sub/"],
}


@pytest.mark.asyncio
class TestFetchDirContentsKeepsPathsOutOfLogs:
    """
    The lines a directory fetch writes, at every level, leave out the folder
    path and the listing's entries, which are paths too. What each line
    reports instead (the queue reference, the counts, the error class) stays
    in its message.
    """

    @pytest.fixture
    def fetch_records(self, real_storage_fetch, mocker, caplog):
        """
        Fetch ``SENTINEL_DIR`` at DEBUG against a storage API answering
        ``response`` and return every record logged, from any logger.
        """

        async def _run(response: MockHttpResponse) -> list[logging.LogRecord]:
            future = asyncio.Future()
            future.set_result(response)
            mocker.patch.object(http_client.session, "get", return_value=future)
            with caplog.at_level(logging.DEBUG):
                await _fetch_dir_contents(SENTINEL_DIR)
            return caplog.records

        return _run

    @pytest.fixture
    def unreadable_404(self, mocker):
        response = MockHttpResponse(status=404)
        mocker.patch.object(
            response, "text", side_effect=ConnectionResetError(SENTINEL_DIR)
        )
        return response

    @pytest.fixture
    def redis_hydrated_records(self, mock_hydrate, caplog):
        """Fetch ``SENTINEL_DIR`` from a Redis hit at DEBUG; return the records."""

        async def _run() -> list[logging.LogRecord]:
            mock_hydrate.return_value = DirectoryContents.from_redis(
                authorized=True,
                files=set(SENTINEL_LISTING["sub_resource_addresses"]),
                folders=set(SENTINEL_LISTING["subfolder_addresses"]),
                expires_at=time.time() + 100,
                prev={},
                dir_path=SENTINEL_DIR,
            )
            with caplog.at_level(logging.DEBUG):
                await _fetch_dir_contents(SENTINEL_DIR)
            return caplog.records

        return _run

    async def test_a_listing_logs_no_path(self, fetch_records):
        records = await fetch_records(MockHttpResponse(json_response=SENTINEL_LISTING))

        assert not any(SENTINEL_NAME in str(r.__dict__) for r in records)

    async def test_a_listing_logs_its_counts(self, fetch_records):
        records = await fetch_records(MockHttpResponse(json_response=SENTINEL_LISTING))

        assert "Storage API listing returned 2 files and 1 folders" in [
            r.getMessage() for r in records
        ]

    async def test_a_storage_api_hydration_names_the_queue(self, fetch_records):
        records = await fetch_records(MockHttpResponse(json_response=SENTINEL_LISTING))

        assert any(
            r.getMessage().startswith(
                "hydrated dir from storage api for queue "
                f"{redact_reconnect_token(RECONNECT_TOKEN)} in "
            )
            for r in records
        )

    async def test_an_unreadable_404_logs_no_path(self, fetch_records, unreadable_404):
        records = await fetch_records(unreadable_404)

        assert not any(SENTINEL_NAME in str(r.__dict__) for r in records)

    async def test_an_unreadable_404_logs_the_error_class(
        self, fetch_records, unreadable_404
    ):
        records = await fetch_records(unreadable_404)

        assert "storage listing 404 body unreadable (ConnectionResetError)" in [
            r.getMessage() for r in records
        ]

    async def test_a_redis_hydration_logs_no_path(self, redis_hydrated_records):
        records = await redis_hydrated_records()

        assert not any(SENTINEL_NAME in str(r.__dict__) for r in records)

    async def test_a_redis_hydration_names_the_queue(self, redis_hydrated_records):
        records = await redis_hydrated_records()

        assert any(
            r.getMessage().startswith(
                "hydrated dir from redis for queue "
                f"{redact_reconnect_token(RECONNECT_TOKEN)} in "
            )
            for r in records
        )


@pytest.mark.asyncio
class TestFetchDirContentsLogHygiene:
    """
    Both hydration DEBUG lines name the queue by redacted reference.

    They fire on every directory a storage-filtered stream touches, which
    makes them the highest-volume place a reconnect token could have ended
    up in the log aggregator.
    """

    @pytest.fixture
    def non_durable_cache(self, mocker):
        """Bind the cache to a non-durable queue's broker name."""
        instance = StorageCache(CACHE_SCOPE)
        mocker.patch.object(StorageCache, "get_instance", return_value=instance)
        return instance

    @pytest.fixture
    def hydration_debug_records(self, caplog, non_durable_cache, mock_hydrate):
        """
        Drive one directory fetch and hand back the DEBUG lines it emitted.

        ``source`` selects which of the two branches runs: the Redis hit or
        the storage-API fallback. Both are exercised, because each writes
        its own line with its own ``extra``.
        """

        async def _run(source):
            if source == "redis":
                mock_hydrate.return_value = DirectoryContents.from_redis(
                    authorized=True,
                    files={"a.txt"},
                    folders=set(),
                    expires_at=time.time() + 100,
                    prev={},
                    dir_path="test-address",
                )

            with caplog.at_level(
                logging.DEBUG, logger=storage_permissions_cache.logger.name
            ):
                await _fetch_dir_contents("test-address")

            return [r for r in caplog.records if r.levelno == logging.DEBUG]

        return _run

    @pytest.mark.parametrize("source", ["redis", "storage_api"])
    async def test_a_hydration_line_is_emitted(self, source, hydration_debug_records):
        # Guards the guards below: an empty capture would make them vacuous.
        assert await hydration_debug_records(source) != []

    @pytest.mark.parametrize("source", ["redis", "storage_api"])
    async def test_the_hydration_line_carries_the_redacted_reference(
        self, source, hydration_debug_records
    ):
        records = await hydration_debug_records(source)

        assert all(
            record.queue_ref == redact_reconnect_token(RECONNECT_TOKEN)
            for record in records
        )

    @pytest.mark.parametrize("source", ["redis", "storage_api"])
    async def test_no_hydration_line_carries_the_token(
        self, source, hydration_debug_records
    ):
        records = await hydration_debug_records(source)

        assert [r for r in records if RECONNECT_TOKEN in str(r.__dict__)] == []
