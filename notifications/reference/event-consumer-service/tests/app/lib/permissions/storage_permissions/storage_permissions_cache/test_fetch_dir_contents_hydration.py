# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions_cache import (
    _fetch_dir_contents,
)

# --------------------------------------------------------------------------
# Redis-first hydration in _fetch_dir_contents (Bee ox / Epic .hn)
# --------------------------------------------------------------------------


@pytest.fixture
def mock_record_hydrate(mocker):
    return mocker.patch.object(
        storage_permissions_cache.cache_hydration_metrics, "record_hydrate"
    )


@pytest.mark.asyncio
class TestRedisHydration:
    @pytest.fixture
    def cache_key(self):
        return "test-key"

    @pytest.fixture(autouse=True)
    def cache_key_mock(self, cache_key, mocker):
        return mocker.patch.object(
            storage_permissions_cache, "_cache_key", return_value=cache_key
        )

    @pytest_asyncio.fixture
    async def empty_cache(self, cache_key, cache_instance):
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass
        yield cache_instance
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    @pytest.fixture
    def hydrated_contents(self):
        contents = DirectoryContents.from_redis(
            authorized=True,
            files={"a.txt"},
            folders={"sub"},
            expires_at=time.time() + 100,
            prev={},
            dir_path="test-address",
        )
        return contents

    async def test_does_not_attempt_redis_hydration_when_in_memory_entry_is_fresh(
        self,
        mock_hydrate,
        mock_record_hydrate,
        mock_api_fetch,
        cache_instance,
        cache_key,
    ):
        # Seed cache with fresh entry.
        cache_instance[cache_key] = DirectoryContents(file_paths=["x"], folder_paths=[])

        await _fetch_dir_contents("test-address")

        mock_hydrate.assert_not_called()
        mock_record_hydrate.assert_not_called()
        mock_api_fetch.assert_not_called()

        del cache_instance[cache_key]

    async def test_returns_redis_hydrated_dir_contents_on_cache_miss(
        self, empty_cache, mock_hydrate, mock_api_fetch, hydrated_contents
    ):
        mock_hydrate.return_value = hydrated_contents

        result = await _fetch_dir_contents("test-address")

        assert result is hydrated_contents
        mock_api_fetch.assert_not_called()

    async def test_populates_in_memory_cache_from_redis_on_hydration_hit(
        self, empty_cache, mock_hydrate, hydrated_contents, cache_key
    ):
        mock_hydrate.return_value = hydrated_contents

        await _fetch_dir_contents("test-address")

        assert empty_cache[cache_key] is hydrated_contents

    async def test_emits_redis_source_metric_on_redis_hit(
        self, empty_cache, mock_hydrate, mock_record_hydrate, hydrated_contents
    ):
        mock_hydrate.return_value = hydrated_contents

        await _fetch_dir_contents("test-address")

        mock_record_hydrate.assert_called_once()
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "redis"
        assert isinstance(args[1], float)

    async def test_falls_back_to_storage_api_on_redis_miss(
        self, empty_cache, mock_hydrate, mock_api_fetch, mock_record_hydrate
    ):
        mock_hydrate.return_value = None

        await _fetch_dir_contents("test-address")

        mock_api_fetch.assert_called_once_with("test-address")
        mock_record_hydrate.assert_called_once()
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "storage_api"
        assert isinstance(args[1], float)

    async def test_replace_dir_enqueue_still_fires_on_storage_api_fallback(
        self, empty_cache, mock_hydrate, mock_api_fetch, patch_writer_for_op
    ):
        mock_hydrate.return_value = None
        new_contents = DirectoryContents(
            file_paths=["a"], folder_paths=["sub"], dir_path="test-address"
        )
        mock_api_fetch.return_value = new_contents

        await _fetch_dir_contents("test-address")

        assert len(patch_writer_for_op.ops) == 1
        assert isinstance(patch_writer_for_op.ops[0], redis_cache.replace_dir)

    async def test_replace_dir_enqueue_does_not_fire_on_redis_hit(
        self, empty_cache, mock_hydrate, hydrated_contents, patch_writer_for_op
    ):
        mock_hydrate.return_value = hydrated_contents

        await _fetch_dir_contents("test-address")

        assert patch_writer_for_op.ops == []

    async def test_falls_back_to_storage_api_on_redis_connection_error(
        self, empty_cache, mock_hydrate, mock_api_fetch, mock_record_hydrate
    ):
        # The helper's contract: it absorbs ConnectionError internally and
        # returns None. So at this layer we just simulate the helper's
        # observable behavior: returns None on error.
        mock_hydrate.return_value = None

        # Sanity: even if a connection error were to leak through, we want
        # _fetch_dir_contents to keep working.
        result = await _fetch_dir_contents("test-address")

        assert result is mock_api_fetch.return_value
        mock_api_fetch.assert_called_once_with("test-address")
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "storage_api"

    async def test_emits_storage_api_source_metric_when_redis_disabled(
        self,
        empty_cache,
        mock_hydrate,
        mock_api_fetch,
        mock_record_hydrate,
        mocker,
    ):
        # Helper short-circuits to None when redis_enabled is False; the
        # wired call site sees None and falls through, emitting source=storage_api.
        mocker.patch.object(_settings_module.settings, "redis_enabled", False)
        mock_hydrate.return_value = None

        await _fetch_dir_contents("test-address")

        mock_api_fetch.assert_called_once()
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "storage_api"


@pytest.mark.asyncio
class TestRedisHydrationOnExpiredEntry:
    @pytest.fixture
    def cache_key(self):
        return "test-key"

    @pytest.fixture(autouse=True)
    def cache_key_mock(self, cache_key, mocker):
        return mocker.patch.object(
            storage_permissions_cache, "_cache_key", return_value=cache_key
        )

    @pytest_asyncio.fixture
    async def expired_entry(self, cache_key, cache_instance):
        old = DirectoryContents(file_paths=["a", "disappears"], folder_paths=[])
        old.expires_at = time.time() - 1
        cache_instance[cache_key] = old
        yield old
        try:
            del cache_instance[cache_key]
        except KeyError:
            pass

    async def test_uses_redis_hydration_when_in_memory_entry_expired_and_redis_hits(
        self,
        expired_entry,
        mock_hydrate,
        mock_api_fetch,
        mock_record_hydrate,
    ):
        hydrated = DirectoryContents.from_redis(
            authorized=True,
            files={"a"},
            folders=set(),
            expires_at=time.time() + 100,
            prev={},
            dir_path="test-address",
        )
        mock_hydrate.return_value = hydrated

        result = await _fetch_dir_contents("test-address")

        assert result is hydrated
        mock_api_fetch.assert_not_called()
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "redis"

    async def test_absorb_disappeared_paths_parity_preserved_on_redis_hit(
        self, expired_entry, mock_hydrate, mock_api_fetch, mocker
    ):
        mocker.patch.object(
            _settings_module.settings, "previously_visible_paths_ttl_seconds", 100
        )
        hydrated = DirectoryContents.from_redis(
            authorized=True,
            files={"a"},
            folders=set(),
            expires_at=time.time() + 100,
            prev={},
            dir_path="test-address",
        )
        mock_hydrate.return_value = hydrated

        result = await _fetch_dir_contents("test-address")

        # The absorbed disappeared path "disappears" from the old entry
        # must survive into the hydrated DirectoryContents.
        assert "disappears" in result.previously_visible_paths

    async def test_falls_back_to_storage_api_on_expired_entry_redis_miss(
        self, expired_entry, mock_hydrate, mock_api_fetch, mock_record_hydrate
    ):
        mock_hydrate.return_value = None

        await _fetch_dir_contents("test-address")

        mock_api_fetch.assert_called_once_with("test-address")
        args, _ = mock_record_hydrate.call_args
        assert args[0] == "storage_api"
