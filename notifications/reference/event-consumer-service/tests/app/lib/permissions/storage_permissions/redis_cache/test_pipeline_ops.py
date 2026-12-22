# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for how each ``redis_cache`` Op stages its commands on a pipeline."""

import pytest
from redis.asyncio.client import Pipeline
from unittest.mock import call

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache
from tests.app.lib.permissions.storage_permissions.redis_cache.samples import (
    DIR_PATH,
    SCOPE_KEY,
)

# --- Op class apply_to() tests ---


# Pipeline staging methods (sadd/srem/hset/hdel/delete/expire) are sync on the
# real redis-py async pipeline; only execute() is a coroutine. create_autospec
# against the real class produces the right MagicMock/AsyncMock split per the
# subtask's "AsyncMock(autospec=True) against a redis-py async pipeline" intent.
@pytest.fixture
def pipeline(mocker):
    return mocker.create_autospec(Pipeline, instance=True)


@pytest.fixture
def fixed_ttl(mocker):
    """Pin ttl_seconds() so EXPIRE assertions can use a known value."""
    mocker.patch.object(redis_cache, "ttl_seconds", return_value=42)
    return 42


FILES_KEY = f"cache:{SCOPE_KEY}:files:/projects/alpha"
FOLDERS_KEY = f"cache:{SCOPE_KEY}:folders:/projects/alpha"
PREV_KEY = f"cache:{SCOPE_KEY}:prev:/projects/alpha"
META_KEY = f"cache:{SCOPE_KEY}:meta:/projects/alpha"
DIRS_KEY = f"cache:{SCOPE_KEY}:dirs"


class TestAddFile:
    def test_stages_sadd_then_expire_in_order(self, pipeline, fixed_ttl):
        redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f.txt").apply_to(pipeline)
        assert pipeline.method_calls == [
            call.sadd(FILES_KEY, "f.txt"),
            call.expire(FILES_KEY, fixed_ttl),
        ]

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f.txt").apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_handles_path_with_special_characters(self, pipeline, fixed_ttl):
        redis_cache.add_file(SCOPE_KEY, DIR_PATH, "weird path/with:colons#?").apply_to(
            pipeline
        )
        assert pipeline.method_calls == [
            call.sadd(FILES_KEY, "weird path/with:colons#?"),
            call.expire(FILES_KEY, fixed_ttl),
        ]

    def test_equality_for_identical_fields(self):
        a = redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f.txt")
        b = redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f.txt")
        assert a == b

    def test_inequality_for_different_path(self):
        a = redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f.txt")
        b = redis_cache.add_file(SCOPE_KEY, DIR_PATH, "g.txt")
        assert a != b


class TestRemoveFile:
    def test_stages_only_srem(self, pipeline):
        redis_cache.remove_file(SCOPE_KEY, DIR_PATH, "f.txt").apply_to(pipeline)
        assert pipeline.method_calls == [call.srem(FILES_KEY, "f.txt")]

    def test_does_not_stage_expire(self, pipeline):
        redis_cache.remove_file(SCOPE_KEY, DIR_PATH, "f.txt").apply_to(pipeline)
        pipeline.expire.assert_not_called()

    def test_does_not_call_execute(self, pipeline):
        redis_cache.remove_file(SCOPE_KEY, DIR_PATH, "f.txt").apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_equality_for_identical_fields(self):
        a = redis_cache.remove_file(SCOPE_KEY, DIR_PATH, "f.txt")
        b = redis_cache.remove_file(SCOPE_KEY, DIR_PATH, "f.txt")
        assert a == b


class TestAddFolder:
    def test_stages_sadd_then_expire_in_order(self, pipeline, fixed_ttl):
        redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "sub").apply_to(pipeline)
        assert pipeline.method_calls == [
            call.sadd(FOLDERS_KEY, "sub"),
            call.expire(FOLDERS_KEY, fixed_ttl),
        ]

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "sub").apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_handles_path_with_special_characters(self, pipeline, fixed_ttl):
        redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "/a b/c#d").apply_to(pipeline)
        assert pipeline.method_calls == [
            call.sadd(FOLDERS_KEY, "/a b/c#d"),
            call.expire(FOLDERS_KEY, fixed_ttl),
        ]

    def test_equality_for_identical_fields(self):
        a = redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "sub")
        b = redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "sub")
        assert a == b


class TestRemoveFolder:
    def test_stages_only_srem(self, pipeline):
        redis_cache.remove_folder(SCOPE_KEY, DIR_PATH, "sub").apply_to(pipeline)
        assert pipeline.method_calls == [call.srem(FOLDERS_KEY, "sub")]

    def test_does_not_stage_expire(self, pipeline):
        redis_cache.remove_folder(SCOPE_KEY, DIR_PATH, "sub").apply_to(pipeline)
        pipeline.expire.assert_not_called()

    def test_does_not_call_execute(self, pipeline):
        redis_cache.remove_folder(SCOPE_KEY, DIR_PATH, "sub").apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_equality_for_identical_fields(self):
        a = redis_cache.remove_folder(SCOPE_KEY, DIR_PATH, "sub")
        b = redis_cache.remove_folder(SCOPE_KEY, DIR_PATH, "sub")
        assert a == b


class TestSetMeta:
    def test_stages_hset_then_expire_in_order(self, pipeline, fixed_ttl):
        redis_cache.set_meta(SCOPE_KEY, DIR_PATH, True, 1234.5).apply_to(pipeline)
        assert pipeline.method_calls == [
            call.hset(META_KEY, mapping={"authorized": 1, "expires_at": 1234.5}),
            call.expire(META_KEY, fixed_ttl),
        ]

    def test_stores_authorized_false_as_int_zero(self, pipeline, fixed_ttl):
        redis_cache.set_meta(SCOPE_KEY, DIR_PATH, False, 9.0).apply_to(pipeline)
        assert pipeline.method_calls == [
            call.hset(META_KEY, mapping={"authorized": 0, "expires_at": 9.0}),
            call.expire(META_KEY, fixed_ttl),
        ]

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.set_meta(SCOPE_KEY, DIR_PATH, True, 1234.5).apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_equality_for_identical_fields(self):
        a = redis_cache.set_meta(SCOPE_KEY, DIR_PATH, True, 1.0)
        b = redis_cache.set_meta(SCOPE_KEY, DIR_PATH, True, 1.0)
        assert a == b


class TestSetPrev:
    def test_stages_per_entry_hset_then_single_expire(self, pipeline, fixed_ttl):
        entries = {"a.txt": 100.0, "b.txt": 200.0}
        redis_cache.set_prev(SCOPE_KEY, DIR_PATH, entries).apply_to(pipeline)
        assert pipeline.method_calls == [
            call.hset(PREV_KEY, "a.txt", 100.0),
            call.hset(PREV_KEY, "b.txt", 200.0),
            call.expire(PREV_KEY, fixed_ttl),
        ]

    def test_empty_mapping_stages_zero_pipeline_calls(self, pipeline, fixed_ttl):
        redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {}).apply_to(pipeline)
        assert pipeline.method_calls == []

    def test_empty_mapping_does_not_stage_expire(self, pipeline, fixed_ttl):
        redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {}).apply_to(pipeline)
        pipeline.expire.assert_not_called()

    def test_long_member_list_pipelines_in_one_call(self, pipeline, fixed_ttl):
        entries = {f"path-{i}": float(i) for i in range(500)}
        redis_cache.set_prev(SCOPE_KEY, DIR_PATH, entries).apply_to(pipeline)
        expected = [call.hset(PREV_KEY, f"path-{i}", float(i)) for i in range(500)]
        expected.append(call.expire(PREV_KEY, fixed_ttl))
        assert pipeline.method_calls == expected

    def test_handles_paths_with_special_characters(self, pipeline, fixed_ttl):
        redis_cache.set_prev(
            SCOPE_KEY, DIR_PATH, {"a:b#c?": 1.0, "/x y/z": 2.0}
        ).apply_to(pipeline)
        assert pipeline.method_calls == [
            call.hset(PREV_KEY, "a:b#c?", 1.0),
            call.hset(PREV_KEY, "/x y/z", 2.0),
            call.expire(PREV_KEY, fixed_ttl),
        ]

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {"a": 1.0}).apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_equality_for_identical_fields(self):
        a = redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {"a": 1.0})
        b = redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {"a": 1.0})
        assert a == b


class TestDelPrev:
    def test_stages_only_hdel(self, pipeline):
        redis_cache.del_prev(SCOPE_KEY, DIR_PATH, "a.txt").apply_to(pipeline)
        assert pipeline.method_calls == [call.hdel(PREV_KEY, "a.txt")]

    def test_does_not_stage_expire(self, pipeline):
        redis_cache.del_prev(SCOPE_KEY, DIR_PATH, "a.txt").apply_to(pipeline)
        pipeline.expire.assert_not_called()

    def test_does_not_call_execute(self, pipeline):
        redis_cache.del_prev(SCOPE_KEY, DIR_PATH, "a.txt").apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_equality_for_identical_fields(self):
        a = redis_cache.del_prev(SCOPE_KEY, DIR_PATH, "a.txt")
        b = redis_cache.del_prev(SCOPE_KEY, DIR_PATH, "a.txt")
        assert a == b


class TestEnsureDirIndex:
    def test_stages_sadd_then_expire_in_order(self, pipeline, fixed_ttl):
        redis_cache.ensure_dir_index(SCOPE_KEY, DIR_PATH).apply_to(pipeline)
        assert pipeline.method_calls == [
            call.sadd(DIRS_KEY, DIR_PATH),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.ensure_dir_index(SCOPE_KEY, DIR_PATH).apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_handles_dir_path_with_special_characters(self, pipeline, fixed_ttl):
        redis_cache.ensure_dir_index(SCOPE_KEY, "/a b/c:d#?").apply_to(pipeline)
        assert pipeline.method_calls == [
            call.sadd(DIRS_KEY, "/a b/c:d#?"),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_equality_for_identical_fields(self):
        a = redis_cache.ensure_dir_index(SCOPE_KEY, DIR_PATH)
        b = redis_cache.ensure_dir_index(SCOPE_KEY, DIR_PATH)
        assert a == b


class TestReplaceDir:
    def test_stages_full_sequence_with_populated_collections(self, pipeline, fixed_ttl):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            files=frozenset({"f1"}),
            folders=frozenset({"d1"}),
            authorized=True,
            expires_at=99.0,
            prev={"p1": 1.0},
        )
        op.apply_to(pipeline)
        assert pipeline.method_calls == [
            call.delete(FILES_KEY),
            call.delete(FOLDERS_KEY),
            call.delete(PREV_KEY),
            call.sadd(FILES_KEY, "f1"),
            call.expire(FILES_KEY, fixed_ttl),
            call.sadd(FOLDERS_KEY, "d1"),
            call.expire(FOLDERS_KEY, fixed_ttl),
            call.hset(META_KEY, mapping={"authorized": 1, "expires_at": 99.0}),
            call.expire(META_KEY, fixed_ttl),
            call.hset(PREV_KEY, "p1", 1.0),
            call.expire(PREV_KEY, fixed_ttl),
            call.sadd(DIRS_KEY, DIR_PATH),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_stages_full_sequence_with_empty_collections(self, pipeline, fixed_ttl):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            authorized=False,
            expires_at=0.0,
        )
        op.apply_to(pipeline)
        assert pipeline.method_calls == [
            call.delete(FILES_KEY),
            call.delete(FOLDERS_KEY),
            call.delete(PREV_KEY),
            call.hset(META_KEY, mapping={"authorized": 0, "expires_at": 0.0}),
            call.expire(META_KEY, fixed_ttl),
            call.sadd(DIRS_KEY, DIR_PATH),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_stages_expire_only_on_files_key_when_folders_empty(
        self, pipeline, fixed_ttl
    ):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            files=frozenset({"f1"}),
            authorized=True,
            expires_at=99.0,
        )
        op.apply_to(pipeline)
        assert pipeline.method_calls == [
            call.delete(FILES_KEY),
            call.delete(FOLDERS_KEY),
            call.delete(PREV_KEY),
            call.sadd(FILES_KEY, "f1"),
            call.expire(FILES_KEY, fixed_ttl),
            call.hset(META_KEY, mapping={"authorized": 1, "expires_at": 99.0}),
            call.expire(META_KEY, fixed_ttl),
            call.sadd(DIRS_KEY, DIR_PATH),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_stages_expire_only_on_folders_key_when_files_empty(
        self, pipeline, fixed_ttl
    ):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            folders=frozenset({"d1"}),
            authorized=True,
            expires_at=99.0,
        )
        op.apply_to(pipeline)
        assert pipeline.method_calls == [
            call.delete(FILES_KEY),
            call.delete(FOLDERS_KEY),
            call.delete(PREV_KEY),
            call.sadd(FOLDERS_KEY, "d1"),
            call.expire(FOLDERS_KEY, fixed_ttl),
            call.hset(META_KEY, mapping={"authorized": 1, "expires_at": 99.0}),
            call.expire(META_KEY, fixed_ttl),
            call.sadd(DIRS_KEY, DIR_PATH),
            call.expire(DIRS_KEY, fixed_ttl),
        ]

    def test_delete_precedes_sadd_on_files_key(self, pipeline, fixed_ttl):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            files=frozenset({"f1"}),
        )
        op.apply_to(pipeline)
        files_calls = [
            i
            for i, c in enumerate(pipeline.method_calls)
            if c.args and c.args[0] == FILES_KEY
        ]
        first_delete = next(
            i for i in files_calls if pipeline.method_calls[i][0] == "delete"
        )
        first_sadd = next(
            i for i in files_calls if pipeline.method_calls[i][0] == "sadd"
        )
        assert first_delete < first_sadd

    def test_delete_precedes_sadd_on_folders_key(self, pipeline, fixed_ttl):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            folders=frozenset({"d1"}),
        )
        op.apply_to(pipeline)
        folders_calls = [
            i
            for i, c in enumerate(pipeline.method_calls)
            if c.args and c.args[0] == FOLDERS_KEY
        ]
        first_delete = next(
            i for i in folders_calls if pipeline.method_calls[i][0] == "delete"
        )
        first_sadd = next(
            i for i in folders_calls if pipeline.method_calls[i][0] == "sadd"
        )
        assert first_delete < first_sadd

    def test_delete_precedes_hset_on_prev_key(self, pipeline, fixed_ttl):
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            prev={"p1": 1.0},
        )
        op.apply_to(pipeline)
        prev_calls = [
            i
            for i, c in enumerate(pipeline.method_calls)
            if c.args and c.args[0] == PREV_KEY
        ]
        first_delete = next(
            i for i in prev_calls if pipeline.method_calls[i][0] == "delete"
        )
        first_hset = next(
            i for i in prev_calls if pipeline.method_calls[i][0] == "hset"
        )
        assert first_delete < first_hset

    def test_does_not_call_execute(self, pipeline, fixed_ttl):
        redis_cache.replace_dir(SCOPE_KEY, DIR_PATH).apply_to(pipeline)
        pipeline.execute.assert_not_called()

    def test_long_member_lists_pipelined_in_one_sadd_per_set(self, pipeline, fixed_ttl):
        files = frozenset(f"f{i}" for i in range(500))
        folders = frozenset(f"d{i}" for i in range(500))
        op = redis_cache.replace_dir(
            scope_key=SCOPE_KEY,
            dir_path=DIR_PATH,
            files=files,
            folders=folders,
        )
        op.apply_to(pipeline)
        sadd_files = [
            c
            for c in pipeline.method_calls
            if c[0] == "sadd" and c.args[0] == FILES_KEY
        ]
        sadd_folders = [
            c
            for c in pipeline.method_calls
            if c[0] == "sadd" and c.args[0] == FOLDERS_KEY
        ]
        assert len(sadd_files) == 1
        assert len(sadd_folders) == 1
        assert set(sadd_files[0].args[1:]) == files
        assert set(sadd_folders[0].args[1:]) == folders

    def test_equality_for_identical_fields(self):
        a = redis_cache.replace_dir(
            SCOPE_KEY,
            DIR_PATH,
            files=frozenset({"f1"}),
            folders=frozenset({"d1"}),
            authorized=True,
            expires_at=1.0,
            prev={"p": 2.0},
        )
        b = redis_cache.replace_dir(
            SCOPE_KEY,
            DIR_PATH,
            files=frozenset({"f1"}),
            folders=frozenset({"d1"}),
            authorized=True,
            expires_at=1.0,
            prev={"p": 2.0},
        )
        assert a == b


# Parametrized TTL refresh check across write Ops: every write Op must
# refresh EXPIRE with the value returned by ttl_seconds(), and that value
# must track settings.buffered_ttl_seconds.
@pytest.mark.parametrize(
    "op_factory, expire_keys",
    [
        (
            lambda: redis_cache.add_file(SCOPE_KEY, DIR_PATH, "f"),
            [FILES_KEY],
        ),
        (
            lambda: redis_cache.add_folder(SCOPE_KEY, DIR_PATH, "d"),
            [FOLDERS_KEY],
        ),
        (
            lambda: redis_cache.set_meta(SCOPE_KEY, DIR_PATH, True, 1.0),
            [META_KEY],
        ),
        (
            lambda: redis_cache.set_prev(SCOPE_KEY, DIR_PATH, {"p": 1.0}),
            [PREV_KEY],
        ),
        (
            lambda: redis_cache.ensure_dir_index(SCOPE_KEY, DIR_PATH),
            [DIRS_KEY],
        ),
        (
            lambda: redis_cache.replace_dir(
                SCOPE_KEY,
                DIR_PATH,
                files=frozenset({"f"}),
                folders=frozenset({"d"}),
                prev={"p": 1.0},
            ),
            [FILES_KEY, FOLDERS_KEY, META_KEY, PREV_KEY, DIRS_KEY],
        ),
    ],
)
class TestExpireRefreshesEveryTouchedKey:
    def test_expire_called_with_fixed_ttl(self, op_factory, expire_keys, pipeline):
        ttl = 7
        with pytest.MonkeyPatch.context() as m:
            m.setattr(redis_cache, "ttl_seconds", lambda: ttl)
            op_factory().apply_to(pipeline)
        expire_calls = [c.args for c in pipeline.method_calls if c[0] == "expire"]
        for key in expire_keys:
            assert (key, ttl) in expire_calls

    def test_change_to_buffered_ttl_setting_flows_through(
        self, op_factory, expire_keys, pipeline, mocker
    ):
        mocker.patch.object(
            type(_settings_module.settings),
            "buffered_ttl_seconds",
            new_callable=mocker.PropertyMock,
            return_value=314,
        )
        op_factory().apply_to(pipeline)
        expire_calls = [c.args for c in pipeline.method_calls if c[0] == "expire"]
        for key in expire_keys:
            assert (key, 314) in expire_calls
