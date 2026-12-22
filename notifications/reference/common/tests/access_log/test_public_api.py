# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The names services develop against, pinned so that a rename fails the suite.

The field names of ``AccessLogHooks`` (``published_operations`` included) and
``ParamsInput`` are pinned in ``test_hooks.py``, the two operation-filter
settings in ``tests/config/test_common_settings.py``, the exclusion constants in
``tests/config/test_observability_config.py`` and
``ServerBase.access_log_hooks`` in ``tests/servers/test_server_base.py``. That
the lazy re-export of ``record_rejection`` keeps the REST modules off the gRPC
import path is pinned in ``test_import_isolation.py``.
"""

import ast
import inspect
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import notification_common.access_log as access_log
from notification_common.access_log import (
    handler_api,
    hooks,
    operation_filter,
    records,
)
from notification_common.rest.middleware import access_log_middleware


def _signature(function):
    """Return each parameter's name, kind, default and annotation, in order."""
    return [
        (name, parameter.kind, parameter.default, parameter.annotation)
        for name, parameter in inspect.signature(function).parameters.items()
    ]


class TestAll:
    def test_exports_the_public_names(self):
        assert access_log.__all__ == [
            "AccessLogHooks",
            "ParamsExtractor",
            "ParamsInput",
            "check_operation_filter",
            "record_rejection",
            "record_request_message",
            "set_response_detail",
            "written_length",
        ]


class TestAccessLogHooks:
    def test_is_the_hooks_class(self):
        assert access_log.AccessLogHooks is hooks.AccessLogHooks


class TestParamsInput:
    def test_is_the_extractor_input_class(self):
        assert access_log.ParamsInput is hooks.ParamsInput


class TestParamsExtractor:
    def test_takes_a_params_input_and_returns_a_mapping_or_a_sequence_of_them(
        self,
    ):
        assert (
            access_log.ParamsExtractor
            == Callable[
                [hooks.ParamsInput], Mapping[str, Any] | Sequence[Mapping[str, Any]]
            ]
        )


class TestRecordRejection:
    def test_is_the_middleware_function(self):
        assert access_log.record_rejection is access_log_middleware.record_rejection

    def test_signature_is_scope_status_and_keyword_message(self):
        parameters = inspect.signature(access_log.record_rejection).parameters

        assert [
            (name, parameter.kind, parameter.default)
            for name, parameter in parameters.items()
        ] == [
            ("scope", inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.empty),
            (
                "status",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.empty,
            ),
            ("message", inspect.Parameter.KEYWORD_ONLY, None),
        ]


@pytest.fixture
def uncached_access_log(mocker):
    """
    Return the ``access_log`` module with no ``record_rejection`` cached.

    The first access caches the name in the module's globals, and that cache
    outlives a test, so the globals are patched for the test and restored after
    it; the next access then goes through the module ``__getattr__`` whatever
    ran before.
    """
    mocker.patch.dict(vars(access_log))
    vars(access_log).pop("record_rejection", None)
    return access_log


class TestCheckOperationFilter:
    def test_is_the_operation_filter_function(self):
        assert access_log.check_operation_filter is (
            operation_filter.check_operation_filter
        )

    def test_signature_is_any_number_of_hooks_or_none(self):
        assert (
            _signature(access_log.check_operation_filter),
            inspect.signature(access_log.check_operation_filter).return_annotation,
        ) == (
            [
                (
                    "hooks",
                    inspect.Parameter.VAR_POSITIONAL,
                    inspect.Parameter.empty,
                    hooks.AccessLogHooks | None,
                )
            ],
            None,
        )


class TestSetResponseDetail:
    def test_is_the_handler_api_function(self):
        assert access_log.set_response_detail is handler_api.set_response_detail

    def test_signature_is_one_mapping_or_sequence_of_mappings(self):
        assert (
            _signature(access_log.set_response_detail),
            inspect.signature(access_log.set_response_detail).return_annotation,
        ) == (
            [
                (
                    "detail",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.empty,
                    Mapping[str, Any] | Sequence[Mapping[str, Any]],
                )
            ],
            None,
        )


class TestRecordRequestMessage:
    def test_is_the_handler_api_function(self):
        assert access_log.record_request_message is handler_api.record_request_message

    def test_signature_is_one_params_mapping(self):
        assert (
            _signature(access_log.record_request_message),
            inspect.signature(access_log.record_request_message).return_annotation,
        ) == (
            [
                (
                    "params",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.empty,
                    Mapping[str, Any],
                )
            ],
            None,
        )


class TestWrittenLength:
    def test_is_the_records_function(self):
        assert access_log.written_length is records.written_length

    def test_signature_is_one_str_returning_an_int(self):
        assert (
            _signature(access_log.written_length),
            inspect.signature(access_log.written_length).return_annotation,
        ) == (
            [
                (
                    "value",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.empty,
                    str,
                )
            ],
            int,
        )


class TestGetattr:
    """The module ``__getattr__`` that re-exports ``record_rejection`` lazily."""

    def test_first_access_is_the_middleware_function(self, uncached_access_log):
        assert (
            uncached_access_log.record_rejection
            is access_log_middleware.record_rejection
        )

    def test_first_access_caches_the_name(self, uncached_access_log):
        uncached_access_log.record_rejection

        assert (
            vars(uncached_access_log)["record_rejection"]
            is access_log_middleware.record_rejection
        )

    def test_unknown_name_raises_the_standard_error(self):
        with pytest.raises(AttributeError) as error:
            access_log.no_such_name

        assert str(error.value) == (
            "module 'notification_common.access_log' has no attribute 'no_such_name'"
        )

    def test_unknown_name_is_not_an_attribute(self):
        assert hasattr(access_log, "no_such_name") is False


class TestDir:
    def test_lists_the_lazily_imported_name_before_its_first_access(
        self, uncached_access_log
    ):
        assert "record_rejection" in dir(uncached_access_log)

    def test_lists_the_module_globals(self, uncached_access_log):
        assert set(vars(uncached_access_log)) <= set(dir(uncached_access_log))


class TestTypeCheckingReExport:
    """
    The ``if TYPE_CHECKING:`` import that shows type checkers ``record_rejection``.

    No type checker is configured for this repository, so this test stands in
    for one: it reads the package source and checks that the block is there.
    """

    def test_imports_record_rejection_from_the_rest_adapter(self):
        tree = ast.parse(Path(access_log.__file__).read_text())

        assert [
            (statement.module, [alias.name for alias in statement.names])
            for node in tree.body
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
            for statement in node.body
            if isinstance(statement, ast.ImportFrom)
        ] == [
            (
                "notification_common.rest.middleware.access_log_middleware",
                ["record_rejection"],
            )
        ]
