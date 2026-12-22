# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The access-record operation filter: its two rows and their refusals.

Each list renders comma-joined, in order, only while it is non-empty, whether
access records are on or off, and only in the settings ConfigMap. The render
fails on a malformed list, a blank entry or both lists set, whatever the
access-records switch reads, and, while records are on, on a name the service
does not publish. The chart's copy of the published names must equal the
service's ``PUBLISHED_OPERATIONS``.
"""

import json
import shutil

import pytest

from app.config.settings import Settings
from app.lib.observability.access_log_hooks import PUBLISHED_OPERATIONS
from tests.helm.conftest import use_as_environment
from tests.helm.observability_render import (
    ACCESS_LOGS_ON,
    ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
    ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
    POD_SURFACES,
    configmap,
    render_error,
    surface_env,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)

OPERATIONS = "observability.logging.access.operations"

#: Each list, with the row it renders.
LISTS = {
    "include": ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
    "exclude": ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
}

ENABLED = "observability.logging.access.enabled"

#: The access-records switch read as on, as a YAML boolean and as strings
#: the service reads as true.
RECORDS_ON = [
    pytest.param(ACCESS_LOGS_ON, (), id="records-on"),
    pytest.param((), (f"{ENABLED}=yes",), id="records-on-yes"),
    pytest.param((), (f"{ENABLED}=1",), id="records-on-1"),
]

#: The switch read as off: by default, as a YAML boolean, empty, and as
#: strings the service reads as false. A non-empty string is true to Go's
#: template truthiness, so the string cases fail a helper that reads the
#: switch that way instead of as the service does.
RECORDS_OFF = [
    pytest.param((), (), id="records-default"),
    pytest.param((f"{ENABLED}=false",), (), id="records-off"),
    pytest.param((), (f"{ENABLED}=",), id="records-empty"),
    pytest.param((), (f"{ENABLED}=false",), id="records-off-string"),
    pytest.param((), (f"{ENABLED}=0",), id="records-off-0"),
]

#: Two published names, in an order that is not sorted.
TWO_NAMES = ["update_durable_queue", "create_durable_queue"]

#: The refusal of a name the service does not publish, up to the names it
#: lists: "<message>; use one of: <the chart's published names>".
UNPUBLISHED = "is not an operation this service publishes; use one of: "


def _list(name: str, entries) -> str:
    """A ``--set-json`` pair that sets one list."""
    return f"{OPERATIONS}.{name}={json.dumps(entries)}"


def _rows(set_values=(), set_strings=(), set_json=()) -> dict[str, str]:
    """The operation rows the settings ConfigMap renders."""
    data = configmap(set_values, set_strings, set_json)
    return {env: data[env] for env in LISTS.values() if env in data}


class TestOperationRows:
    """Each non-empty list renders one row, comma-joined, in order."""

    def test_no_rows_by_default(self):
        assert _rows() == {}

    @pytest.mark.parametrize(
        "set_values",
        [
            pytest.param((f"{OPERATIONS}=null",), id="operations-null"),
            pytest.param((f"{OPERATIONS}.include=null",), id="include-null"),
            pytest.param((f"{OPERATIONS}.exclude=null",), id="exclude-null"),
            pytest.param(("observability.logging.access=null",), id="access-null"),
        ],
    )
    def test_a_null_block_or_list_renders_no_row(self, set_values):
        assert _rows((*ACCESS_LOGS_ON, *set_values)) == {}

    @pytest.mark.parametrize("name", list(LISTS))
    def test_an_empty_list_renders_no_row(self, name):
        assert _rows(ACCESS_LOGS_ON, set_json=(_list(name, []),)) == {}

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    @pytest.mark.parametrize("name", list(LISTS))
    def test_a_list_renders_comma_joined_in_order(self, name, set_values, set_strings):
        rows = _rows(set_values, set_strings, (_list(name, TWO_NAMES),))

        assert rows == {LISTS[name]: ",".join(TWO_NAMES)}

    @pytest.mark.parametrize("name", list(LISTS))
    def test_a_set_list_renders(self, name):
        rows = _rows(
            (*ACCESS_LOGS_ON, f"{OPERATIONS}.{name}={{{','.join(TWO_NAMES)}}}")
        )

        assert rows == {LISTS[name]: ",".join(TWO_NAMES)}

    @pytest.mark.parametrize("surface", POD_SURFACES)
    @pytest.mark.parametrize("name", list(LISTS))
    def test_no_pod_gets_the_row(self, surface, name):
        env = surface_env(ACCESS_LOGS_ON, set_json=(_list(name, TWO_NAMES),))

        assert LISTS[name] not in env[surface]

    @pytest.mark.parametrize("set_values, set_strings", RECORDS_OFF)
    def test_an_unpublished_name_renders_while_records_are_off(
        self, set_values, set_strings
    ):
        rows = _rows(set_values, set_strings, (_list("include", ["not_an_op"]),))

        assert rows == {ENV_ACCESS_LOG_INCLUDE_OPERATIONS: "not_an_op"}

    def test_an_entry_is_rendered_as_given(self):
        rows = _rows(
            ACCESS_LOGS_ON, set_json=(_list("exclude", [" update_durable_queue "]),)
        )

        assert rows == {ENV_ACCESS_LOG_EXCLUDE_OPERATIONS: " update_durable_queue "}

    def test_the_service_reads_an_entry_stripped(self, monkeypatch):
        data = configmap(
            ACCESS_LOGS_ON, set_json=(_list("exclude", [" update_durable_queue "]),)
        )
        use_as_environment(monkeypatch, data)

        assert Settings().access_log_exclude_operations == ["update_durable_queue"]

    @pytest.mark.parametrize("name", sorted(PUBLISHED_OPERATIONS))
    def test_every_published_name_renders_while_records_are_on(self, name):
        rows = _rows(ACCESS_LOGS_ON, set_json=(_list("include", [name]),))

        assert rows == {ENV_ACCESS_LOG_INCLUDE_OPERATIONS: name}


class TestOperationRefusals:
    """Each malformed value fails the render with its own message."""

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    def test_operations_that_is_not_a_map(self, set_values, set_strings):
        error = render_error((*set_values, f"{OPERATIONS}=a"), set_strings)

        assert (
            "observability.logging.access.operations must be a map with include "
            "and exclude lists" in error
        )

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    @pytest.mark.parametrize("name", list(LISTS))
    def test_a_list_that_is_not_a_list(self, name, set_values, set_strings):
        # The --set slip: a name without {}.
        error = render_error(
            (*set_values, f"{OPERATIONS}.{name}=create_durable_queue"), set_strings
        )

        assert (
            f"observability.logging.access.operations.{name} must be a list of "
            "operation names; with --set, use {name1,name2}" in error
        )

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    @pytest.mark.parametrize("name", list(LISTS))
    def test_an_entry_that_is_not_a_string(self, name, set_values, set_strings):
        error = render_error(set_values, set_strings, (_list(name, [1]),))

        assert (
            f"observability.logging.access.operations.{name} entry 1 must be a "
            "string" in error
        )

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    @pytest.mark.parametrize("name", list(LISTS))
    def test_an_entry_with_a_comma(self, name, set_values, set_strings):
        error = render_error(set_values, set_strings, (_list(name, ["a,b"]),))

        assert (
            f'observability.logging.access.operations.{name} entry "a,b" must not '
            "contain a comma" in error
        )

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    @pytest.mark.parametrize("entry", ["", "  "])
    @pytest.mark.parametrize("name", list(LISTS))
    def test_a_blank_entry(self, name, entry, set_values, set_strings):
        error = render_error(set_values, set_strings, (_list(name, [entry]),))

        assert (
            f'observability.logging.access.operations.{name} entry "{entry}" must '
            "not be empty or only whitespace" in error
        )

    @pytest.mark.parametrize("set_values, set_strings", [*RECORDS_ON, *RECORDS_OFF])
    def test_both_lists_set(self, set_values, set_strings):
        error = render_error(
            set_values,
            set_strings,
            (
                _list("include", ["create_durable_queue"]),
                _list("exclude", ["delete_durable_queue"]),
            ),
        )

        assert (
            "observability.logging.access.operations.include and "
            "observability.logging.access.operations.exclude must not both be set"
            in error
        )

    @pytest.mark.parametrize("set_values, set_strings", RECORDS_ON)
    @pytest.mark.parametrize("name", list(LISTS))
    def test_an_unpublished_name_while_records_are_on(
        self, name, set_values, set_strings
    ):
        error = render_error(set_values, set_strings, (_list(name, ["not_an_op"]),))

        assert (
            f'observability.logging.access.operations.{name} entry "not_an_op" '
            f"{UNPUBLISHED}" in error
        )

    @pytest.mark.parametrize("name", ["health_check", "channel_pool_metrics"])
    def test_a_route_that_writes_no_record_is_unpublished(self, name):
        error = render_error(ACCESS_LOGS_ON, set_json=(_list("include", [name]),))

        assert f'entry "{name}" {UNPUBLISHED}' in error

    def test_the_chart_names_the_published_set(self):
        error = render_error(ACCESS_LOGS_ON, set_json=(_list("include", ["x"]),))

        names = error.split(UNPUBLISHED, 1)[1].splitlines()[0]
        assert names == ", ".join(sorted(PUBLISHED_OPERATIONS))


class TestOperationRefusalOrder:
    """
    An entry is checked as a string, then for a comma, then for being blank,
    then for being published; both lists set is checked last.
    """

    def test_a_comma_is_reported_before_an_unpublished_name(self):
        error = render_error(ACCESS_LOGS_ON, set_json=(_list("include", ["a,b"]),))

        assert "must not contain a comma" in error

    def test_a_blank_entry_is_reported_before_an_unpublished_name(self):
        error = render_error(ACCESS_LOGS_ON, set_json=(_list("include", ["  "]),))

        assert "must not be empty or only whitespace" in error

    def test_an_unpublished_name_is_reported_before_both_lists_set(self):
        error = render_error(
            ACCESS_LOGS_ON,
            set_json=(
                _list("include", ["not_an_op"]),
                _list("exclude", ["create_durable_queue"]),
            ),
        )

        assert UNPUBLISHED in error

    def test_a_malformed_entry_is_reported_before_both_lists_set(self):
        error = render_error(
            set_json=(
                _list("include", [1]),
                _list("exclude", ["create_durable_queue"]),
            ),
        )

        assert "entry 1 must be a string" in error
