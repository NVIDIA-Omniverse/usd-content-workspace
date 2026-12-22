# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``hydrate_all_dirs_from_redis`` and its log hygiene."""

import logging

import pytest
import redis.exceptions as redis_exceptions

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents
from app.lib.permissions.storage_permissions.storage_cache import StorageCache
from app.lib.queue_names import redact_reconnect_token

from tests.fixtures.dropped_storage_events import (
    DROPPED,
    unauthorized_entry_with_drops,
)

# The hydrate helpers take a cache SCOPE, and the only queues that hydrate
# storage permissions are non-durable ones -- whose name embeds the stream's
# reconnect token. Used by the log-hygiene tests (``TestHydrateLogHygiene``),
# which are the only ones that care what the scope's queue half looks like.
from tests.fixtures.reconnect_token import RECONNECT_TOKEN
from tests.app.lib.permissions.storage_permissions.redis_cache.samples import (
    DIR_PATH,
    SCOPE,
    SCOPE_KEY,
)

# --- hydrate_all_dirs_from_redis tests ---


@pytest.mark.asyncio
class TestHydrateAllDirsFromRedis:
    @pytest.fixture
    def cache_dict(self):
        # A real StorageCache, not a plain dict: installing over an existing
        # key reads the cache's scope to report the replaced entry's drops.
        # Constructing one directly leaves the ContextVar untouched.
        return StorageCache(SCOPE)

    @pytest.fixture
    def hydrated(self):
        """A representative populated DirectoryContents for hydration returns."""

        def _make(dir_path: str) -> DirectoryContents:
            return DirectoryContents.from_redis(
                authorized=True,
                files={"f1"},
                folders=set(),
                expires_at=1_000_500.0,
                prev={},
                dir_path=dir_path,
            )

        return _make

    @pytest.fixture
    def redis_client_with_smembers(self, mocker):
        """
        Patch ``redis_cache.redis_client.redis_client`` with an
        AsyncMock client whose ``smembers`` is awaitable. The drainer
        uses ``await client.smembers(...)`` directly (not pipelined).
        """
        client = mocker.AsyncMock()
        mocker.patch.object(redis_cache.redis_client, "redis_client", client)
        return client

    async def test_happy_path_three_dirs_all_hydrate(
        self, mocker, cache_dict, redis_client_with_smembers, hydrated
    ):
        redis_client_with_smembers.smembers.return_value = {
            b"/dir/a",
            b"/dir/b",
            b"/dir/c",
        }
        per_dir = mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=lambda qid, dp: hydrated(dp)),
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 3
        assert per_dir.await_count == 3
        called_dirs = sorted(c.args[1] for c in per_dir.await_args_list)
        assert called_dirs == ["/dir/a", "/dir/b", "/dir/c"]

    async def test_happy_path_populates_cache_dict_with_per_dir_keys(
        self, mocker, cache_dict, redis_client_with_smembers, hydrated
    ):
        redis_client_with_smembers.smembers.return_value = {b"/dir/a", b"/dir/b"}
        mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=lambda qid, dp: hydrated(dp)),
        )

        await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert set(cache_dict.keys()) == {
            "storage-permissions:/dir/a",
            "storage-permissions:/dir/b",
        }
        assert cache_dict["storage-permissions:/dir/a"].dir_path == "/dir/a"
        assert cache_dict["storage-permissions:/dir/b"].dir_path == "/dir/b"

    async def test_calls_smembers_on_dirs_index_key(
        self, mocker, cache_dict, redis_client_with_smembers
    ):
        redis_client_with_smembers.smembers.return_value = set()
        mocker.patch.object(redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock())

        await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        redis_client_with_smembers.smembers.assert_awaited_once_with(
            redis_cache.dirs_key(SCOPE_KEY)
        )

    async def test_empty_index_returns_zero_and_no_per_dir_calls(
        self, mocker, cache_dict, redis_client_with_smembers
    ):
        redis_client_with_smembers.smembers.return_value = set()
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 0
        per_dir.assert_not_awaited()
        assert cache_dict == {}

    async def test_redis_disabled_returns_zero_and_no_redis_calls(
        self, mocker, cache_dict, redis_client_with_smembers
    ):
        mocker.patch.object(_settings_module.settings, "redis_enabled", False)
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 0
        redis_client_with_smembers.smembers.assert_not_called()
        per_dir.assert_not_awaited()
        assert cache_dict == {}

    async def test_no_redis_client_returns_zero(self, mocker, cache_dict):
        mocker.patch.object(redis_cache.redis_client, "redis_client", None)
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 0
        per_dir.assert_not_awaited()
        assert cache_dict == {}

    async def test_smembers_connection_error_returns_zero_no_exception_escapes(
        self, mocker, cache_dict, redis_client_with_smembers, caplog
    ):
        redis_client_with_smembers.smembers.side_effect = (
            redis_exceptions.ConnectionError("boom")
        )
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        try:
            with caplog.at_level(logging.WARNING, logger=redis_cache.logger.name):
                count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)
        except Exception as exc:  # pragma: no cover - assertion below
            pytest.fail(f"hydrate_all_dirs_from_redis raised: {exc!r}")

        assert count == 0
        per_dir.assert_not_awaited()
        assert cache_dict == {}
        assert any(
            "redis hydrate_all failed" in record.message for record in caplog.records
        )

    async def test_smembers_timeout_error_returns_zero(
        self, mocker, cache_dict, redis_client_with_smembers
    ):
        redis_client_with_smembers.smembers.side_effect = redis_exceptions.TimeoutError(
            "slow"
        )
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 0
        per_dir.assert_not_awaited()

    async def test_smembers_os_error_returns_zero(
        self, mocker, cache_dict, redis_client_with_smembers
    ):
        redis_client_with_smembers.smembers.side_effect = OSError("network down")
        per_dir = mocker.patch.object(
            redis_cache, "hydrate_dir_from_redis", mocker.AsyncMock()
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 0
        per_dir.assert_not_awaited()

    async def test_partial_hydration_skips_none_returning_dirs(
        self, mocker, cache_dict, redis_client_with_smembers, hydrated
    ):
        redis_client_with_smembers.smembers.return_value = {
            b"/dir/a",
            b"/dir/b",
            b"/dir/c",
        }

        async def fake_hydrate(qid, dp):
            if dp == "/dir/b":
                return None
            return hydrated(dp)

        mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=fake_hydrate),
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 2
        assert set(cache_dict.keys()) == {
            "storage-permissions:/dir/a",
            "storage-permissions:/dir/c",
        }
        assert "storage-permissions:/dir/b" not in cache_dict

    async def test_str_members_decoded_path_handled(
        self, mocker, cache_dict, redis_client_with_smembers, hydrated
    ):
        # Defensive: redis-py with decode_responses=True returns str members;
        # the helper handles both bytes and str without raising.
        redis_client_with_smembers.smembers.return_value = {"/dir/a"}
        mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=lambda qid, dp: hydrated(dp)),
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 1
        assert "storage-permissions:/dir/a" in cache_dict

    async def test_continues_on_per_dir_hydration_returning_none(
        self, mocker, cache_dict, redis_client_with_smembers, hydrated
    ):
        # Per the ticket: hydrate_dir_from_redis already absorbs Redis
        # connection errors internally and returns None, so the bulk
        # function's per-dir resilience is observed via the None-return
        # case rather than via raised exceptions. Names that contract
        # explicitly so the per-dir continuation is regression-protected
        # if hydrate_dir_from_redis's internal try/except ever shrinks.
        redis_client_with_smembers.smembers.return_value = {
            b"/dir/a",
            b"/dir/b",
            b"/dir/c",
        }

        async def fake_hydrate(qid, dp):
            if dp in {"/dir/a", "/dir/c"}:
                return None
            return hydrated(dp)

        mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=fake_hydrate),
        )

        count = await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert count == 1
        assert set(cache_dict.keys()) == {"storage-permissions:/dir/b"}

    # A filter update that names no storage filters reaches this helper on a
    # cache that may already hold entries. Hydrating a directory replaces its
    # entry, and the replaced entry's drops are reported as it leaves.

    @pytest.fixture
    def hydrates_dir_a(self, mocker, redis_client_with_smembers, hydrated):
        """Make the dirs index name ``/dir/a`` and Redis hydrate it."""
        redis_client_with_smembers.smembers.return_value = {b"/dir/a"}
        mocker.patch.object(
            redis_cache,
            "hydrate_dir_from_redis",
            mocker.AsyncMock(side_effect=lambda qid, dp: hydrated(dp)),
        )

    async def test_reports_the_drops_of_a_replaced_entry(
        self, cache_dict, hydrates_dir_a, drop_reports
    ):
        cache_dict["storage-permissions:/dir/a"] = unauthorized_entry_with_drops(
            "/dir/a"
        )

        await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        [record] = drop_reports()
        assert record.dropped_events == DROPPED

    async def test_reports_nothing_for_a_replaced_entry_without_drops(
        self, cache_dict, hydrates_dir_a, drop_reports
    ):
        cache_dict["storage-permissions:/dir/a"] = unauthorized_entry_with_drops(
            "/dir/a", dropped=0
        )

        await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert drop_reports() == []

    async def test_installs_the_hydrated_entry_over_the_replaced_one(
        self, cache_dict, hydrates_dir_a
    ):
        cache_dict["storage-permissions:/dir/a"] = unauthorized_entry_with_drops(
            "/dir/a"
        )

        await redis_cache.hydrate_all_dirs_from_redis(SCOPE, cache_dict)

        assert cache_dict["storage-permissions:/dir/a"].authorized is True


@pytest.mark.asyncio
class TestHydrateLogHygiene:
    """
    The hydrate warnings name the queue, and the queue they run for is a
    non-durable one whose broker name embeds the stream's reconnect token.

    The Redis keys keep the exact name -- the cache would point at nothing
    otherwise -- so the redaction has to happen at the log line and nowhere
    else, which is what these pin. The directory is left out of the warning
    altogether: it is the client's folder path, which stays out of every log
    line. The queue reference is in the message text as well as the extras,
    because the log formatters write no record extras.
    """

    @pytest.fixture
    def hydrate_dir_warning(self, mock_pipeline, mock_redis_client, freeze_now, caplog):
        """The record ``hydrate_dir_from_redis`` emits when Redis is down."""

        async def _run():
            mock_pipeline.execute.side_effect = redis_exceptions.ConnectionError("boom")
            with caplog.at_level(logging.WARNING, logger=redis_cache.logger.name):
                await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)
            return next(
                r for r in caplog.records if "redis hydrate failed" in r.message
            )

        return _run

    @pytest.fixture
    def hydrate_all_warning(self, mocker, caplog):
        """The record ``hydrate_all_dirs_from_redis`` emits when Redis is down."""

        async def _run():
            client = mocker.AsyncMock()
            client.smembers.side_effect = redis_exceptions.ConnectionError("boom")
            mocker.patch.object(redis_cache.redis_client, "redis_client", client)

            with caplog.at_level(logging.WARNING, logger=redis_cache.logger.name):
                await redis_cache.hydrate_all_dirs_from_redis(SCOPE, {})
            return next(
                r for r in caplog.records if "redis hydrate_all failed" in r.message
            )

        return _run

    async def test_the_dir_warning_carries_the_redacted_reference(
        self, hydrate_dir_warning
    ):
        record = await hydrate_dir_warning()

        assert record.queue_ref == redact_reconnect_token(RECONNECT_TOKEN)

    async def test_the_dir_warning_does_not_carry_the_token(self, hydrate_dir_warning):
        record = await hydrate_dir_warning()

        assert RECONNECT_TOKEN not in str(record.__dict__)

    async def test_the_dir_warning_does_not_name_the_directory(
        self, hydrate_dir_warning
    ):
        record = await hydrate_dir_warning()

        assert DIR_PATH not in str(record.__dict__)

    async def test_the_hydrate_all_warning_carries_the_redacted_reference(
        self, hydrate_all_warning
    ):
        record = await hydrate_all_warning()

        assert record.queue_ref == redact_reconnect_token(RECONNECT_TOKEN)

    async def test_the_hydrate_all_warning_does_not_carry_the_token(
        self, hydrate_all_warning
    ):
        record = await hydrate_all_warning()

        assert RECONNECT_TOKEN not in str(record.__dict__)

    async def test_the_dir_warning_message_names_the_queue(self, hydrate_dir_warning):
        record = await hydrate_dir_warning()

        assert record.getMessage() == (
            f"redis hydrate failed for queue {redact_reconnect_token(RECONNECT_TOKEN)}"
        )

    async def test_the_hydrate_all_warning_message_names_the_queue(
        self, hydrate_all_warning
    ):
        record = await hydrate_all_warning()

        assert record.getMessage() == (
            "redis hydrate_all failed reading dirs index for queue "
            f"{redact_reconnect_token(RECONNECT_TOKEN)}"
        )


class TestHydrateAllDirsFromRedisImportSurface:
    def test_imports_as_top_level(self):
        # The ticket calls out top-level importability so consumers
        # (storage_permissions_cache) can `from ... import
        # hydrate_all_dirs_from_redis` without circular-import grief.
        from app.lib.permissions.storage_permissions.redis_cache import (
            hydrate_all_dirs_from_redis,
        )

        assert callable(hydrate_all_dirs_from_redis)
