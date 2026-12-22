# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``hydrate_dir_from_redis`` and ``DirectoryContents.from_redis``."""

import logging

import pytest
import redis.exceptions as redis_exceptions
from unittest.mock import call

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents
from tests.app.lib.permissions.storage_permissions.redis_cache.samples import (
    DIR_PATH,
    SCOPE,
    SCOPE_KEY,
)


def _populated_pipeline_result(*, expires_at: float, authorized: bool = True):
    """
    Build the 4-tuple shape the helper unpacks from ``pipeline.execute()``:
    (meta_hgetall_dict, files_smembers_set, folders_smembers_set, prev_hgetall_dict).
    All keys/values are bytes — matching real Redis responses with
    decode_responses=False.
    """
    meta = {
        b"authorized": b"1" if authorized else b"0",
        b"expires_at": str(expires_at).encode("utf-8"),
    }
    files = {b"f1.txt", b"f2.txt"}
    folders = {b"sub-a", b"sub-b"}
    prev = {b"gone.txt": b"500.5", b"also-gone.txt": b"600.0"}
    return [meta, files, folders, prev]


# --- hydrate_dir_from_redis + DirectoryContents.from_redis tests ---


@pytest.mark.asyncio
class TestHydrateFromRedis:
    async def test_returns_dir_contents_when_pipeline_returns_full_state(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.return_value = _populated_pipeline_result(
            expires_at=freeze_now + 100
        )

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert isinstance(result, DirectoryContents)
        assert result.authorized is True
        assert result.resource_paths == {"f1.txt", "f2.txt"}
        assert result.folders == {"sub-a", "sub-b"}
        assert result.expires_at == freeze_now + 100
        assert result.previously_visible_paths == {
            "gone.txt": 500.5,
            "also-gone.txt": 600.0,
        }
        assert result.dir_path == DIR_PATH

    async def test_returns_none_when_meta_hash_is_absent(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.return_value = [{}, set(), set(), {}]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_when_meta_expires_at_is_in_the_past(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.return_value = _populated_pipeline_result(
            expires_at=freeze_now - 1.0
        )

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_when_meta_expires_at_is_now(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        # expires_at is the first stale instant, so a cached entry whose
        # expiry equals the pinned clock is not hydrated.
        mock_pipeline.execute.return_value = _populated_pipeline_result(
            expires_at=freeze_now
        )

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_when_meta_expires_at_is_malformed(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        meta = {b"authorized": b"1", b"expires_at": b"not-a-number"}
        mock_pipeline.execute.return_value = [meta, set(), set(), {}]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_when_meta_expires_at_is_missing(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        meta = {b"authorized": b"1"}
        mock_pipeline.execute.return_value = [meta, set(), set(), {}]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_when_redis_disabled(self, mocker, mock_redis_client):
        mocker.patch.object(_settings_module.settings, "redis_enabled", False)

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None
        mock_redis_client.pipeline.assert_not_called()

    async def test_returns_none_when_redis_client_is_none(self, mocker):
        mocker.patch.object(redis_cache.redis_client, "redis_client", None)

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_unauthorized_dir_contents_when_meta_authorized_is_false(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        meta = {
            b"authorized": b"0",
            b"expires_at": str(freeze_now + 100).encode("utf-8"),
        }
        mock_pipeline.execute.return_value = [meta, set(), set(), {}]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert isinstance(result, DirectoryContents)
        assert result.authorized is False
        assert result.resource_paths is None
        assert result.folders is None

    async def test_returns_none_on_redis_connection_error(
        self, mock_pipeline, mock_redis_client, freeze_now, caplog
    ):
        mock_pipeline.execute.side_effect = redis_exceptions.ConnectionError("boom")

        with caplog.at_level(logging.WARNING, logger=redis_cache.logger.name):
            result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None
        assert any(
            "redis hydrate failed" in record.message for record in caplog.records
        )

    async def test_returns_none_on_redis_timeout_error(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.side_effect = redis_exceptions.TimeoutError("slow")

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_returns_none_on_os_error(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.side_effect = OSError("network down")

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is None

    async def test_issues_pipeline_with_four_expected_ops_in_order(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.return_value = _populated_pipeline_result(
            expires_at=freeze_now + 100
        )

        await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert mock_pipeline.method_calls == [
            call.hgetall(redis_cache.meta_key(SCOPE_KEY, DIR_PATH)),
            call.smembers(redis_cache.files_key(SCOPE_KEY, DIR_PATH)),
            call.smembers(redis_cache.folders_key(SCOPE_KEY, DIR_PATH)),
            call.hgetall(redis_cache.prev_key(SCOPE_KEY, DIR_PATH)),
            call.execute(),
        ]

    async def test_issues_exactly_one_pipeline_per_call(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        mock_pipeline.execute.return_value = _populated_pipeline_result(
            expires_at=freeze_now + 100
        )

        await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        mock_redis_client.pipeline.assert_called_once_with()

    async def test_silently_drops_malformed_prev_entries(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        meta = {
            b"authorized": b"1",
            b"expires_at": str(freeze_now + 100).encode("utf-8"),
        }
        prev = {
            b"good.txt": b"123.5",
            b"bad.txt": b"not-a-number",
        }
        mock_pipeline.execute.return_value = [meta, set(), set(), prev]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result is not None
        assert result.previously_visible_paths == {"good.txt": 123.5}

    async def test_decodes_files_and_folders_as_utf8_strings(
        self, mock_pipeline, mock_redis_client, freeze_now
    ):
        meta = {
            b"authorized": b"1",
            b"expires_at": str(freeze_now + 100).encode("utf-8"),
        }
        files = {"resumé.txt".encode("utf-8")}
        folders = {"sub-folder".encode("utf-8")}
        mock_pipeline.execute.return_value = [meta, files, folders, {}]

        result = await redis_cache.hydrate_dir_from_redis(SCOPE, DIR_PATH)

        assert result.resource_paths == {"resumé.txt"}
        assert result.folders == {"sub-folder"}


class TestDirectoryContentsFromRedis:
    def test_constructs_authorized_instance_without_expires_at_override(self):
        result = DirectoryContents.from_redis(
            authorized=True,
            files={"a.txt"},
            folders={"sub"},
            expires_at=42.0,
            prev={"p": 1.0},
            dir_path=DIR_PATH,
        )

        assert result.authorized is True
        assert result.resource_paths == {"a.txt"}
        assert result.folders == {"sub"}
        assert result.expires_at == 42.0
        assert result.previously_visible_paths == {"p": 1.0}
        assert result.dir_path == DIR_PATH

    def test_unauthorized_instance_has_none_resource_paths_and_folders(self):
        result = DirectoryContents.from_redis(
            authorized=False,
            files=set(),
            folders=set(),
            expires_at=42.0,
            prev={},
            dir_path=DIR_PATH,
        )

        assert result.authorized is False
        assert result.resource_paths is None
        assert result.folders is None

    def test_copies_prev_dict_so_caller_mutations_dont_leak_in(self):
        prev = {"p": 1.0}
        result = DirectoryContents.from_redis(
            authorized=True,
            files=set(),
            folders=set(),
            expires_at=42.0,
            prev=prev,
            dir_path=DIR_PATH,
        )

        prev["new"] = 9.0

        assert result.previously_visible_paths == {"p": 1.0}

    def test_does_not_call_init(self, mocker):
        # __init__ overwrites expires_at based on authorized flag; from_redis
        # must skip that path so the persisted Redis expires_at survives.
        spy = mocker.spy(DirectoryContents, "__init__")

        DirectoryContents.from_redis(
            authorized=True,
            files=set(),
            folders=set(),
            expires_at=42.0,
            prev={},
            dir_path=DIR_PATH,
        )

        spy.assert_not_called()
