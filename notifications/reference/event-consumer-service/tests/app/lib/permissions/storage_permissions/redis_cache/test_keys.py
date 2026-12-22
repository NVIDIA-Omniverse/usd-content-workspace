# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ``redis_cache`` key builders and TTL accessor."""

import pytest

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache

from tests.fixtures.cache_scope import SECOND_CACHE_SCOPE
from tests.app.lib.permissions.storage_permissions.redis_cache.samples import (
    DIR_PATH,
    SCOPE_KEY,
)

#: A second scope on the SAME queue, one principal over. Its keys must not
#: collide with ``SCOPE_KEY``'s.
OTHER_SCOPE_KEY = SECOND_CACHE_SCOPE.key

UUID_SCOPE_KEY = "8a3b9d2e-4c12-4f9a-9b7e-1d2c3e4f5a6b"


class TestMetaKey:
    def test_returns_exact_key_for_representative_input(self):
        assert (
            redis_cache.meta_key(SCOPE_KEY, DIR_PATH)
            == f"cache:{SCOPE_KEY}:meta:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_is_empty(self):
        assert redis_cache.meta_key(SCOPE_KEY, "") == f"cache:{SCOPE_KEY}:meta:"

    def test_returns_exact_key_for_uuid_queue_id_with_hyphens(self):
        assert redis_cache.meta_key(UUID_SCOPE_KEY, DIR_PATH) == (
            f"cache:{UUID_SCOPE_KEY}:meta:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_contains_colons(self):
        assert (
            redis_cache.meta_key(SCOPE_KEY, "a:b:c") == f"cache:{SCOPE_KEY}:meta:a:b:c"
        )

    def test_returns_exact_key_when_dir_path_contains_special_characters(self):
        assert (
            redis_cache.meta_key(SCOPE_KEY, "/a b/c#d?e")
            == f"cache:{SCOPE_KEY}:meta:/a b/c#d?e"
        )

    def test_same_inputs_produce_same_key(self):
        assert redis_cache.meta_key(SCOPE_KEY, DIR_PATH) == redis_cache.meta_key(
            SCOPE_KEY, DIR_PATH
        )


class TestFilesKey:
    def test_returns_exact_key_for_representative_input(self):
        assert (
            redis_cache.files_key(SCOPE_KEY, DIR_PATH)
            == f"cache:{SCOPE_KEY}:files:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_is_empty(self):
        assert redis_cache.files_key(SCOPE_KEY, "") == f"cache:{SCOPE_KEY}:files:"

    def test_returns_exact_key_for_uuid_queue_id_with_hyphens(self):
        assert redis_cache.files_key(UUID_SCOPE_KEY, DIR_PATH) == (
            f"cache:{UUID_SCOPE_KEY}:files:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_contains_colons(self):
        assert (
            redis_cache.files_key(SCOPE_KEY, "a:b:c")
            == f"cache:{SCOPE_KEY}:files:a:b:c"
        )

    def test_returns_exact_key_when_dir_path_contains_special_characters(self):
        assert (
            redis_cache.files_key(SCOPE_KEY, "/a b/c#d?e")
            == f"cache:{SCOPE_KEY}:files:/a b/c#d?e"
        )

    def test_same_inputs_produce_same_key(self):
        assert redis_cache.files_key(SCOPE_KEY, DIR_PATH) == redis_cache.files_key(
            SCOPE_KEY, DIR_PATH
        )


class TestFoldersKey:
    def test_returns_exact_key_for_representative_input(self):
        assert (
            redis_cache.folders_key(SCOPE_KEY, DIR_PATH)
            == f"cache:{SCOPE_KEY}:folders:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_is_empty(self):
        assert redis_cache.folders_key(SCOPE_KEY, "") == f"cache:{SCOPE_KEY}:folders:"

    def test_returns_exact_key_for_uuid_queue_id_with_hyphens(self):
        assert redis_cache.folders_key(UUID_SCOPE_KEY, DIR_PATH) == (
            f"cache:{UUID_SCOPE_KEY}:folders:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_contains_colons(self):
        assert (
            redis_cache.folders_key(SCOPE_KEY, "a:b:c")
            == f"cache:{SCOPE_KEY}:folders:a:b:c"
        )

    def test_returns_exact_key_when_dir_path_contains_special_characters(self):
        assert (
            redis_cache.folders_key(SCOPE_KEY, "/a b/c#d?e")
            == f"cache:{SCOPE_KEY}:folders:/a b/c#d?e"
        )

    def test_same_inputs_produce_same_key(self):
        assert redis_cache.folders_key(SCOPE_KEY, DIR_PATH) == (
            redis_cache.folders_key(SCOPE_KEY, DIR_PATH)
        )


class TestPrevKey:
    def test_returns_exact_key_for_representative_input(self):
        assert (
            redis_cache.prev_key(SCOPE_KEY, DIR_PATH)
            == f"cache:{SCOPE_KEY}:prev:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_is_empty(self):
        assert redis_cache.prev_key(SCOPE_KEY, "") == f"cache:{SCOPE_KEY}:prev:"

    def test_returns_exact_key_for_uuid_queue_id_with_hyphens(self):
        assert redis_cache.prev_key(UUID_SCOPE_KEY, DIR_PATH) == (
            f"cache:{UUID_SCOPE_KEY}:prev:/projects/alpha"
        )

    def test_returns_exact_key_when_dir_path_contains_colons(self):
        assert (
            redis_cache.prev_key(SCOPE_KEY, "a:b:c") == f"cache:{SCOPE_KEY}:prev:a:b:c"
        )

    def test_returns_exact_key_when_dir_path_contains_special_characters(self):
        assert (
            redis_cache.prev_key(SCOPE_KEY, "/a b/c#d?e")
            == f"cache:{SCOPE_KEY}:prev:/a b/c#d?e"
        )

    def test_same_inputs_produce_same_key(self):
        assert redis_cache.prev_key(SCOPE_KEY, DIR_PATH) == redis_cache.prev_key(
            SCOPE_KEY, DIR_PATH
        )


class TestDirsKey:
    def test_returns_exact_key_for_representative_input(self):
        assert redis_cache.dirs_key(SCOPE_KEY) == f"cache:{SCOPE_KEY}:dirs"

    def test_returns_exact_key_for_uuid_queue_id_with_hyphens(self):
        assert redis_cache.dirs_key(UUID_SCOPE_KEY) == f"cache:{UUID_SCOPE_KEY}:dirs"

    def test_returns_exact_key_when_queue_id_is_empty(self):
        assert redis_cache.dirs_key("") == "cache::dirs"

    def test_same_inputs_produce_same_key(self):
        assert redis_cache.dirs_key(SCOPE_KEY) == redis_cache.dirs_key(SCOPE_KEY)


class TestDirPathNotNormalized:
    def test_meta_key_preserves_trailing_slash(self):
        assert (
            redis_cache.meta_key(SCOPE_KEY, "/foo/") == f"cache:{SCOPE_KEY}:meta:/foo/"
        )

    def test_files_key_preserves_trailing_slash(self):
        assert (
            redis_cache.files_key(SCOPE_KEY, "/foo/")
            == f"cache:{SCOPE_KEY}:files:/foo/"
        )

    def test_folders_key_preserves_trailing_slash(self):
        assert (
            redis_cache.folders_key(SCOPE_KEY, "/foo/")
            == f"cache:{SCOPE_KEY}:folders:/foo/"
        )

    def test_prev_key_preserves_trailing_slash(self):
        assert (
            redis_cache.prev_key(SCOPE_KEY, "/foo/") == f"cache:{SCOPE_KEY}:prev:/foo/"
        )

    def test_meta_key_preserves_dir_path_without_leading_slash(self):
        assert redis_cache.meta_key(SCOPE_KEY, "foo") == f"cache:{SCOPE_KEY}:meta:foo"

    def test_files_key_preserves_dir_path_without_leading_slash(self):
        assert redis_cache.files_key(SCOPE_KEY, "foo") == f"cache:{SCOPE_KEY}:files:foo"

    def test_folders_key_preserves_dir_path_without_leading_slash(self):
        assert (
            redis_cache.folders_key(SCOPE_KEY, "foo")
            == f"cache:{SCOPE_KEY}:folders:foo"
        )

    def test_prev_key_preserves_dir_path_without_leading_slash(self):
        assert redis_cache.prev_key(SCOPE_KEY, "foo") == f"cache:{SCOPE_KEY}:prev:foo"


class TestKeysAreNamespacedPerScope:
    """
    The isolation the scope key exists for, at the storage layer: two
    principals attached to ONE non-durable queue must never read or
    overwrite each other's cached directory state.
    """

    @pytest.mark.parametrize(
        "key_helper",
        [
            redis_cache.meta_key,
            redis_cache.files_key,
            redis_cache.folders_key,
            redis_cache.prev_key,
        ],
        ids=["meta", "files", "folders", "prev"],
    )
    def test_per_dir_key_differs_between_two_scopes_on_one_queue(self, key_helper):
        assert key_helper(SCOPE_KEY, DIR_PATH) != key_helper(OTHER_SCOPE_KEY, DIR_PATH)

    def test_dirs_index_key_differs_between_two_scopes_on_one_queue(self):
        # The reconnect path reads this index to decide what to hydrate, so
        # a shared one would hand a second principal the first's directory
        # list even if every per-dir key were separate.
        assert redis_cache.dirs_key(SCOPE_KEY) != redis_cache.dirs_key(OTHER_SCOPE_KEY)

    def test_key_carries_the_principal_reference(self):
        assert SECOND_CACHE_SCOPE.principal_ref in redis_cache.dirs_key(OTHER_SCOPE_KEY)


class TestTtlAccessor:
    def test_returns_buffered_ttl_seconds_from_settings(self):
        assert (
            redis_cache.ttl_seconds() == _settings_module.settings.buffered_ttl_seconds
        )

    def test_returns_int(self):
        assert isinstance(redis_cache.ttl_seconds(), int)

    def test_reflects_changes_to_underlying_setting(self, mocker):
        mocker.patch.object(
            type(_settings_module.settings),
            "buffered_ttl_seconds",
            new_callable=mocker.PropertyMock,
        ).return_value = 999
        assert redis_cache.ttl_seconds() == 999
