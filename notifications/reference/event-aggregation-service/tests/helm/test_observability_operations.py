# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The operation-filter rows of the chart's `observability` block.

`observability.logging.access.operations.include` and `.exclude` each render
one row, comma-joined in list order, only while the list is non-empty, and
whether access records are on or off. The accessLogOperations helper fails the
render on a malformed list, on a blank entry and on both lists set, whether
access records are on or off. While access records are on, it also fails on a
name the service does not publish, as the service then refuses to start on
one; while they are off, the service ignores the lists, and so does that
check.

The chart holds its own copy of the published names. The refusal message
lists them, and `TestPublishedNamesMatchTheService` ties that list to
`ACCESS_LOG_HOOKS.published_operations`, the set the service validates against.
"""

import re

import pytest

from app.config.settings import Settings
from app.lib.observability.access_log_hooks import ACCESS_LOG_HOOKS
from tests.helm.conftest import (
    ACCESS_RECORDS_ON,
    BATCH_PUBLISH_EVENTS,
    ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
    ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
    PUBLISH_EVENT,
    apply_rendered_data,
    render_error,
    requires_helm,
    settings_data,
)

pytestmark = requires_helm

OPERATIONS = "observability.logging.access.operations"
RECORDS_SWITCH = "observability.logging.access.enabled"

# Each list's values key, env var and settings field.
LISTS = {
    "include": (ENV_ACCESS_LOG_INCLUDE_OPERATIONS, "access_log_include_operations"),
    "exclude": (ENV_ACCESS_LOG_EXCLUDE_OPERATIONS, "access_log_exclude_operations"),
}

PUBLISHED = sorted(ACCESS_LOG_HOOKS.published_operations)

# Access records on and off. Every check but the unknown-name one fails the
# render either way, so that a mistake shows at install, before records are
# turned on.
RECORDS = {"records-on": ACCESS_RECORDS_ON, "records-off": ()}

# Names that are not operations the service publishes: the health route's and
# the discovery call's names, which are excluded from the records, and a
# published name in the gRPC method's spelling, as matching is exact.
UNKNOWN_NAMES = ["health_check", "list_services", "PublishEvent"]

# Entries the service would drop when it strips and drops blank names, so that
# an include list would select other operations than it reads as selecting.
BLANK_ENTRIES = [pytest.param("", id="empty"), pytest.param(" ", id="whitespace")]

# The message's list of published names, at the end of the unknown-name
# refusal.
PUBLISHED_TAIL = re.compile(r"use one of: (.*)$", re.MULTILINE)


def _list_params() -> list:
    return [pytest.param(name, id=name) for name in LISTS]


def _records_params() -> list:
    return [pytest.param(values, id=name) for name, values in RECORDS.items()]


def _set_list(setting: str, entries: str) -> str:
    """The `--set-json` value that sets one list to a JSON array."""
    return f"{OPERATIONS}.{setting}={entries}"


def _list_data(setting: str, entries: list[str], *extra_set: str) -> dict:
    """The ConfigMap data with one list set to the entries."""
    quoted = ", ".join(f'"{entry}"' for entry in entries)
    return settings_data(*extra_set, set_json=(_set_list(setting, f"[{quoted}]"),))


def _list_error(setting: str, entries: str, *extra_set: str) -> str:
    """The render error with one list set to a JSON value."""
    return render_error(*extra_set, set_json=(_set_list(setting, entries),))


def _entry_message(setting: str, entry: str, rule: str) -> str:
    """The refusal of one quoted entry of one list."""
    return f'{OPERATIONS}.{setting} entry "{entry}" {rule}'


def _unknown_message(setting: str, entry: str) -> str:
    return _entry_message(
        setting,
        entry,
        "is not an operation this service publishes; use one of: "
        + ", ".join(PUBLISHED),
    )


class TestOperationRows:
    """Each list renders its own row, comma-joined, only while it is set."""

    @pytest.mark.parametrize(
        "env", [ENV_ACCESS_LOG_INCLUDE_OPERATIONS, ENV_ACCESS_LOG_EXCLUDE_OPERATIONS]
    )
    def test_default_render_has_no_row(self, default_data, env):
        assert env not in default_data

    @pytest.mark.parametrize("records", _records_params())
    @pytest.mark.parametrize("setting", _list_params())
    @pytest.mark.parametrize(
        "entries",
        [
            pytest.param([PUBLISH_EVENT], id="one"),
            pytest.param([PUBLISH_EVENT, BATCH_PUBLISH_EVENTS], id="two"),
            # The reverse order catches a row that sorts the names.
            pytest.param([BATCH_PUBLISH_EVENTS, PUBLISH_EVENT], id="two-reversed"),
        ],
    )
    def test_renders_the_list_comma_joined_in_order(self, setting, entries, records):
        env, _ = LISTS[setting]

        assert _list_data(setting, entries, *records)[env] == ",".join(entries)

    @pytest.mark.parametrize("setting", _list_params())
    def test_renders_no_row_for_the_other_list(self, setting):
        # Catches both rows wired to the same values key.
        (other_env,) = [env for name, (env, _) in LISTS.items() if name != setting]

        assert other_env not in _list_data(setting, [PUBLISH_EVENT])

    @pytest.mark.parametrize("setting", _list_params())
    def test_empty_list_renders_no_row(self, setting):
        env, _ = LISTS[setting]

        assert env not in _list_data(setting, [], *ACCESS_RECORDS_ON)

    @pytest.mark.parametrize("setting", _list_params())
    def test_null_list_renders_no_row(self, setting):
        env, _ = LISTS[setting]
        data = settings_data(*ACCESS_RECORDS_ON, f"{OPERATIONS}.{setting}=null")

        assert env not in data

    def test_null_operations_renders_no_row(self):
        data = settings_data(*ACCESS_RECORDS_ON, f"{OPERATIONS}=null")

        assert not {env for env, _ in LISTS.values()} & set(data)

    @pytest.mark.parametrize("setting", _list_params())
    def test_entry_with_surrounding_whitespace_loads_trimmed(
        self, monkeypatch, setting
    ):
        # The chart joins entries as given and checks the trimmed name, and
        # the service strips each one, so a padded published name is accepted
        # at both ends.
        _, field = LISTS[setting]
        entries = f'[" {PUBLISH_EVENT} "]'
        apply_rendered_data(
            monkeypatch, *ACCESS_RECORDS_ON, set_json=(_set_list(setting, entries),)
        )

        assert getattr(Settings(), field) == [PUBLISH_EVENT]


@pytest.mark.parametrize("records", _records_params())
class TestOperationListRefusals:
    """A malformed operation filter fails the render, with its own message,
    whether access records are on or off."""

    @pytest.mark.parametrize(
        "operations",
        [
            pytest.param(f'"{PUBLISH_EVENT}"', id="string"),
            pytest.param(f'["{PUBLISH_EVENT}"]', id="list"),
        ],
    )
    def test_operations_not_a_map_is_refused(self, records, operations):
        error = render_error(*records, set_json=(f"{OPERATIONS}={operations}",))

        assert f"{OPERATIONS} must be a map with include and exclude lists" in error

    def test_include_set_as_a_string_is_refused_with_the_set_hint(self, records):
        # The common slip: plain `--set` without the braces sets a string.
        error = render_error(*records, f"{OPERATIONS}.include={PUBLISH_EVENT}")

        assert (
            f"{OPERATIONS}.include must be a list of operation names; with --set, "
            "use {name1,name2}"
        ) in error

    def test_exclude_not_a_list_is_refused(self, records):
        error = _list_error("exclude", f'{{"a": "{PUBLISH_EVENT}"}}', *records)

        assert f"{OPERATIONS}.exclude must be a list of operation names" in error

    @pytest.mark.parametrize("setting", _list_params())
    def test_non_string_entry_is_refused(self, records, setting):
        error = _list_error(setting, "[1]", *records)

        assert f"{OPERATIONS}.{setting} entry 1 must be a string" in error

    @pytest.mark.parametrize("setting", _list_params())
    def test_entry_with_a_comma_is_refused_as_a_comma(self, records, setting):
        # With records on, the joined entry is also not a published name;
        # the comma message is the one that names the actual mistake.
        entry = f"{PUBLISH_EVENT},{BATCH_PUBLISH_EVENTS}"
        error = _list_error(setting, f'["{entry}"]', *records)

        assert _entry_message(setting, entry, "must not contain a comma") in error

    @pytest.mark.parametrize("entry", BLANK_ENTRIES)
    @pytest.mark.parametrize("setting", _list_params())
    def test_blank_entry_is_refused_as_blank(self, records, setting, entry):
        error = _list_error(setting, f'["{PUBLISH_EVENT}", "{entry}"]', *records)

        assert (
            _entry_message(setting, entry, "must not be empty or only whitespace")
            in error
        )

    def test_both_lists_set_is_refused(self, records):
        error = render_error(
            *records,
            set_json=(
                _set_list("include", f'["{PUBLISH_EVENT}"]'),
                _set_list("exclude", f'["{BATCH_PUBLISH_EVENTS}"]'),
            ),
        )

        assert (
            f"{OPERATIONS}.include and {OPERATIONS}.exclude must not both be set"
            in error
        )


@pytest.mark.parametrize("setting", _list_params())
class TestOperationNames:
    """While access records are on, only a published name renders; while they
    are off, any name renders, as the service then ignores the lists."""

    @pytest.mark.parametrize("name", UNKNOWN_NAMES)
    def test_unknown_name_is_refused_while_records_are_on(self, setting, name):
        error = _list_error(setting, f'["{name}"]', *ACCESS_RECORDS_ON)

        assert _unknown_message(setting, name) in error

    @pytest.mark.parametrize("name", UNKNOWN_NAMES)
    def test_unknown_name_renders_while_records_are_off(self, setting, name):
        env, _ = LISTS[setting]

        assert _list_data(setting, [name])[env] == name

    @pytest.mark.parametrize("name", PUBLISHED)
    def test_published_name_renders_while_records_are_on(self, setting, name):
        env, _ = LISTS[setting]

        assert _list_data(setting, [name], *ACCESS_RECORDS_ON)[env] == name

    def test_unknown_name_after_a_published_one_is_refused(self, setting):
        # Every entry is checked, not only the first.
        error = _list_error(
            setting, f'["{PUBLISH_EVENT}", "list_services"]', *ACCESS_RECORDS_ON
        )

        assert _unknown_message(setting, "list_services") in error

    @pytest.mark.parametrize("spelling", ["On", "TRUE"])
    def test_records_on_in_any_spelling_refuses_an_unknown_name(
        self, setting, spelling
    ):
        # The switch is read the way the service reads it.
        error = render_error(
            set_string=(f"{RECORDS_SWITCH}={spelling}",),
            set_json=(_set_list(setting, '["list_services"]'),),
        )

        assert _unknown_message(setting, "list_services") in error

    @pytest.mark.parametrize("spelling", ["Off", "false"])
    def test_records_off_in_any_spelling_renders_an_unknown_name(
        self, setting, spelling
    ):
        # A quoted "false" or "Off" is off, which Go template truthiness would
        # read as on.
        env, _ = LISTS[setting]
        data = settings_data(
            set_string=(f"{RECORDS_SWITCH}={spelling}",),
            set_json=(_set_list(setting, '["list_services"]'),),
        )

        assert data[env] == "list_services"


class TestPublishedNamesMatchTheService:
    """The chart's copy of the published names is the service's set.

    The unknown-name refusal lists the chart's copy, so a name the service
    adds or renames without the chart following fails here, rather than as a
    render that refuses a name the service accepts, or the reverse.
    """

    def test_refusal_lists_exactly_the_published_operations(self):
        error = _list_error("include", '["list_services"]', *ACCESS_RECORDS_ON)
        (tail,) = PUBLISHED_TAIL.findall(error)

        assert set(tail.split(", ")) == set(ACCESS_LOG_HOOKS.published_operations)
