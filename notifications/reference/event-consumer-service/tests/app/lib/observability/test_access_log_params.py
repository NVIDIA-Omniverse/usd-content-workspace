# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The bounded ``request.params`` builders of the service's access records.

``filter_groups_params`` lists a filter set's groups and filters in request
order, up to the count caps and the per-record text budget, with the totals
beside them, and lists a group with no filters only when the request's group
names none; ``dead_letter_actions_params`` lists one message's REPLAY and
DISCARD actions the same way. The budget counts each listed value as the
record writes it: ASCII-only JSON, so an escaped character counts as its
escape. Neither builder ever raises.
"""

import datetime
import json
from types import SimpleNamespace

import pytest

from app.lib.observability.access_log_params import (
    MAX_LISTED_DEAD_LETTER_ACTIONS,
    MAX_LISTED_FILTER_GROUPS,
    MAX_LISTED_RESOURCE_FILTERS,
    MAX_LISTED_TEXT_CHARS,
    dead_letter_actions_params,
    filter_groups_params,
)
from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq.dead_letter import DecodedDeadLetter
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    FilterGroup as ProtoFilterGroup,
    ManageDeadLetteredEventsRequest,
    ResourceFilter as ProtoResourceFilter,
)
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN

ACTION = ManageDeadLetteredEventsRequest.Action

#: The API's limits on a listed event type and resource id, in characters.
EVENT_TYPE_MAX = 1024
RESOURCE_ID_MAX = 4096

#: One character of each class the budget counts differently, with the
#: number of characters the record writes for it.
BMP_CHAR = "\u00e9"  # e acute, written as \u00e9
ASTRAL_CHAR = "\U0001f600"  # written as a surrogate pair, \ud83d\ude00
CONTROL_CHAR = "\x01"  # written as \u0001
QUOTE = '"'  # written as \"
BACKSLASH = "\\"  # written as \\
NEWLINE = "\n"  # written as \n

#: The characters the budget tests fill a record with: plain ASCII, which is
#: written as itself, and each class that is written as an escape.
BUDGET_UNITS = [
    pytest.param("r", id="ascii"),
    pytest.param(BMP_CHAR, id="bmp"),
    pytest.param(ASTRAL_CHAR, id="astral"),
    pytest.param(CONTROL_CHAR, id="control"),
    pytest.param(QUOTE, id="quote"),
    pytest.param(BACKSLASH, id="backslash"),
    pytest.param(NEWLINE, id="newline"),
]

#: A REST group ``b`` whose ``filters`` is not an array, which the API refuses.
FILTERS_NOT_AN_ARRAY = [
    pytest.param({"event_type": "b"}, id="missing"),
    pytest.param({"event_type": "b", "filters": None}, id="null"),
    pytest.param(
        {"event_type": "b", "filters": {"filter_type": "eq", "resource_id": "/x/"}},
        id="an-object",
    ),
    pytest.param({"event_type": "b", "filters": "/x/"}, id="a-string"),
]


def _written(value: str) -> int:
    """How many characters the record writes for ``value``, quotes excluded."""
    return len(json.dumps(value)) - 2


def _group(event_type="e", *resource_ids, filter_type="eq") -> dict:
    """A filter group as a REST body carries it."""
    return {
        "event_type": event_type,
        "filters": [
            {"filter_type": filter_type, "resource_id": resource_id}
            for resource_id in resource_ids
        ],
    }


def _listed_resource_ids(params: dict) -> list[str]:
    return [
        resource_filter["resource_id"]
        for group in params["filter_groups"]
        for resource_filter in group["filters"]
    ]


def _counts(params: dict) -> tuple[int, int]:
    return params["filter_group_count"], params["filter_count"]


class TestFilterGroupsParams:
    """What a listed group and filter carry, on both transports."""

    def test_lists_rest_groups_in_request_order(self):
        params = filter_groups_params([_group("a", "/x/"), _group("b", "/y/", "/z/")])

        assert params == {
            "filter_groups": [
                {
                    "event_type": "a",
                    "filters": [{"filter_type": "eq", "resource_id": "/x/"}],
                },
                {
                    "event_type": "b",
                    "filters": [
                        {"filter_type": "eq", "resource_id": "/y/"},
                        {"filter_type": "eq", "resource_id": "/z/"},
                    ],
                },
            ],
            "filter_group_count": 2,
            "filter_count": 3,
        }

    def test_lists_a_proto_group_with_the_rest_filter_type_name(self):
        group = ProtoFilterGroup(
            event_type="a",
            filters=[
                ProtoResourceFilter(
                    filter_type=ProtoResourceFilter.FilterType.FILTER_TYPE_STARTS_WITH_LAZY,
                    resource_id="/x/",
                )
            ],
        )

        params = filter_groups_params([group])

        assert params["filter_groups"] == [
            {
                "event_type": "a",
                "filters": [{"filter_type": "starts_with_lazy", "resource_id": "/x/"}],
            }
        ]

    def test_an_upper_case_rest_name_is_listed_by_its_rest_name(self):
        params = filter_groups_params(
            [_group("a", "/x/", filter_type="STARTS_WITH_GREEDY")]
        )

        assert params["filter_groups"][0]["filters"][0]["filter_type"] == (
            "starts_with_greedy"
        )

    def test_an_empty_resource_id_is_listed(self):
        params = filter_groups_params([_group("a", "")])

        assert _listed_resource_ids(params) == [""]

    @pytest.mark.parametrize(
        "groups",
        [
            pytest.param(None, id="none"),
            pytest.param([], id="empty"),
            pytest.param("[]", id="a-string"),
            pytest.param({"event_type": "a"}, id="an-object"),
            pytest.param(5, id="a-number"),
        ],
    )
    def test_anything_but_an_array_lists_and_counts_nothing(self, groups):
        assert filter_groups_params(groups) == {
            "filter_groups": [],
            "filter_group_count": 0,
            "filter_count": 0,
        }


class TestFilterGroupsParamsLeavesOut:
    """A value the API refuses is left out of the list, and still counted."""

    @pytest.mark.parametrize(
        "event_type",
        [
            pytest.param("e" * (EVENT_TYPE_MAX + 1), id="too-long"),
            pytest.param("", id="empty"),
            pytest.param(5, id="not-a-string"),
            pytest.param(None, id="absent"),
        ],
    )
    def test_a_group_with_a_refused_event_type(self, event_type):
        params = filter_groups_params([_group(event_type, "/x/"), _group("b", "/y/")])

        assert (params["filter_groups"][0]["event_type"], _counts(params)) == (
            "b",
            (2, 2),
        )

    def test_an_event_type_at_the_limit_is_listed(self):
        params = filter_groups_params([_group("e" * EVENT_TYPE_MAX)])

        assert len(params["filter_groups"]) == 1

    @pytest.mark.parametrize(
        "resource_filter",
        [
            pytest.param(
                {"filter_type": "eq", "resource_id": "r" * (RESOURCE_ID_MAX + 1)},
                id="resource-id-too-long",
            ),
            pytest.param({"filter_type": "eq", "resource_id": 5}, id="id-not-a-string"),
            pytest.param({"filter_type": "eq"}, id="id-absent"),
            pytest.param({"filter_type": 99, "resource_id": "/x/"}, id="unknown-int"),
            pytest.param(
                {"filter_type": "contains", "resource_id": "/x/"}, id="unknown-name"
            ),
            pytest.param({"filter_type": True, "resource_id": "/x/"}, id="a-bool"),
            pytest.param({"resource_id": "/x/"}, id="type-absent"),
            pytest.param("/x/", id="not-an-object"),
        ],
    )
    def test_a_refused_filter(self, resource_filter):
        listed = {"filter_type": "eq", "resource_id": "/y/"}
        group = {"event_type": "a", "filters": [resource_filter, listed]}

        params = filter_groups_params([group])

        assert (_listed_resource_ids(params), _counts(params)) == (["/y/"], (1, 2))

    def test_a_resource_id_at_the_limit_is_listed(self):
        resource_id = "r" * RESOURCE_ID_MAX

        params = filter_groups_params([_group("a", resource_id)])

        assert _listed_resource_ids(params) == [resource_id]

    def test_a_group_that_is_not_an_object_is_counted(self):
        params = filter_groups_params([5, "x", None, _group("a", "/x/")])

        assert (len(params["filter_groups"]), _counts(params)) == (1, (4, 1))

    @pytest.mark.parametrize("group", FILTERS_NOT_AN_ARRAY)
    def test_a_filters_field_that_is_not_an_array_counts_no_filters(self, group):
        params = filter_groups_params([group])

        assert _counts(params) == (1, 0)

    def test_an_error_while_reading_returns_what_was_read(self):
        # The second group fails as its filters are read, after the first
        # group is listed and counted.
        class _BrokenGroup(dict):
            def get(self, key, default=None):
                raise RuntimeError("the request broke")

        params = filter_groups_params([_group("a", "/x/"), _BrokenGroup()])

        assert (_listed_resource_ids(params), _counts(params)) == (["/x/"], (1, 1))


class TestFilterGroupsParamsGroupsWithoutListedFilters:
    """
    A group is listed with ``filters: []`` only when the request's group names
    no filters. A group that names filters, none of which can be listed, or
    whose ``filters`` is not an array, ends the listing; the counts stay
    totals.
    """

    @staticmethod
    def _all_left_out() -> list[dict]:
        """A listed group, a group whose filters are all left out, and a third."""
        refused = {
            "event_type": "b",
            "filters": [
                {"filter_type": "contains", "resource_id": "/x/"},
                {"filter_type": "eq", "resource_id": "r" * (RESOURCE_ID_MAX + 1)},
            ],
        }
        return [_group("a", "/a/"), refused, _group("c", "/c/")]

    def test_a_group_whose_filters_are_all_left_out_ends_the_listing(self):
        params = filter_groups_params(self._all_left_out())

        assert [g["event_type"] for g in params["filter_groups"]] == ["a"]

    def test_a_group_whose_filters_are_all_left_out_is_counted(self):
        params = filter_groups_params(self._all_left_out())

        assert _counts(params) == (3, 4)

    @pytest.mark.parametrize("group", FILTERS_NOT_AN_ARRAY)
    def test_a_filters_field_that_is_not_an_array_ends_the_listing(self, group):
        groups = [_group("a", "/a/"), group, _group("c", "/c/")]

        params = filter_groups_params(groups)

        assert (
            [g["event_type"] for g in params["filter_groups"]],
            _counts(params),
        ) == (["a"], (3, 2))

    def test_a_rest_group_with_an_empty_filters_array_is_listed(self):
        params = filter_groups_params([_group("a"), _group("b", "/b/")])

        assert params == {
            "filter_groups": [
                {"event_type": "a", "filters": []},
                {
                    "event_type": "b",
                    "filters": [{"filter_type": "eq", "resource_id": "/b/"}],
                },
            ],
            "filter_group_count": 2,
            "filter_count": 1,
        }

    def test_a_proto_group_with_no_filters_is_listed(self):
        groups = [
            ProtoFilterGroup(event_type="a"),
            ProtoFilterGroup(
                event_type="b",
                filters=[
                    ProtoResourceFilter(
                        filter_type=ProtoResourceFilter.FilterType.FILTER_TYPE_EQ,
                        resource_id="/b/",
                    )
                ],
            ),
        ]

        params = filter_groups_params(groups)

        assert params == {
            "filter_groups": [
                {"event_type": "a", "filters": []},
                {
                    "event_type": "b",
                    "filters": [{"filter_type": "eq", "resource_id": "/b/"}],
                },
            ],
            "filter_group_count": 2,
            "filter_count": 1,
        }


class TestFilterGroupsParamsCaps:
    """The count caps cut the list in request order; the counts stay totals."""

    def test_more_groups_than_the_cap_lists_the_first(self):
        groups = [_group(f"e{i}", "/x/") for i in range(MAX_LISTED_FILTER_GROUPS + 1)]

        params = filter_groups_params(groups)

        assert [g["event_type"] for g in params["filter_groups"]] == [
            f"e{i}" for i in range(MAX_LISTED_FILTER_GROUPS)
        ]

    def test_more_groups_than_the_cap_counts_them_all(self):
        groups = [_group(f"e{i}", "/x/") for i in range(MAX_LISTED_FILTER_GROUPS + 1)]

        params = filter_groups_params(groups)

        assert _counts(params) == (
            MAX_LISTED_FILTER_GROUPS + 1,
            MAX_LISTED_FILTER_GROUPS + 1,
        )

    def test_more_filters_than_the_cap_lists_the_first(self):
        ids = [f"/r{i}/" for i in range(MAX_LISTED_RESOURCE_FILTERS + 1)]

        params = filter_groups_params([_group("a", *ids)])

        assert _listed_resource_ids(params) == ids[:MAX_LISTED_RESOURCE_FILTERS]

    def test_more_filters_than_the_cap_counts_them_all(self):
        ids = [f"/r{i}/" for i in range(MAX_LISTED_RESOURCE_FILTERS + 1)]

        params = filter_groups_params([_group("a", *ids)])

        assert _counts(params) == (1, MAX_LISTED_RESOURCE_FILTERS + 1)

    def test_the_filter_cap_spans_groups(self):
        # Six and six filters: the second group lists four, and the third
        # group, past the cap, is not listed.
        groups = [
            _group("a", *(f"/a{i}/" for i in range(6))),
            _group("b", *(f"/b{i}/" for i in range(6))),
            _group("c", "/c/"),
        ]

        params = filter_groups_params(groups)

        assert (
            [len(g["filters"]) for g in params["filter_groups"]],
            _counts(params),
        ) == ([6, 4], (3, 13))


class TestFilterGroupsParamsTextBudget:
    """
    The listed event types and resource ids, as written, total at most
    ``MAX_LISTED_TEXT_CHARS``; listing stops at the first value past it, and
    the counts stay totals.
    """

    @staticmethod
    def _filling(event_type: str, unit: str, extra: str = "") -> list[dict]:
        """
        One group whose event type and resource ids fill the budget exactly,
        as written: whole ``unit`` runs, then ASCII padding, then ``extra``.
        """
        remaining = MAX_LISTED_TEXT_CHARS - _written(event_type)
        ids = []
        while remaining:
            # Every id stays within the API's character limit.
            run = min(remaining // _written(unit), RESOURCE_ID_MAX // 2)
            padding = 0 if run else remaining
            value = unit * run + "p" * padding
            ids.append(value)
            remaining -= _written(value)
        ids[-1] += extra
        return [_group(event_type, *ids)]

    def test_a_cut_list_still_counts_every_filter(self):
        groups = self._filling("e", "r", extra="x")

        params = filter_groups_params(groups)

        assert _counts(params) == (1, len(groups[0]["filters"]))

    def test_after_the_cut_a_short_value_is_not_listed(self):
        # A long value that does not fit ends the listing at its group, which
        # is not listed with no filters: the short group after it would fit,
        # and is counted, not listed.
        long_id = BMP_CHAR * (MAX_LISTED_TEXT_CHARS // 6)
        groups = [_group("a", "/short/"), _group("b", long_id), _group("c", "/x/")]

        params = filter_groups_params(groups)

        assert (
            [g["event_type"] for g in params["filter_groups"]],
            _listed_resource_ids(params),
            _counts(params),
        ) == (["a"], ["/short/"], (3, 3))

    def test_an_event_type_past_the_budget_ends_the_listing(self):
        groups = self._filling("e", "r") + [_group("next", "/x/")]

        params = filter_groups_params(groups)

        assert (
            [g["event_type"] for g in params["filter_groups"]],
            _counts(params),
        ) == (
            ["e"],
            (2, len(groups[0]["filters"]) + 1),
        )

    @pytest.mark.parametrize("unit", BUDGET_UNITS)
    def test_values_exactly_at_the_budget_are_listed(self, unit):
        groups = self._filling("e", unit)

        params = filter_groups_params(groups)

        assert len(_listed_resource_ids(params)) == len(groups[0]["filters"])

    @pytest.mark.parametrize("unit", BUDGET_UNITS)
    def test_values_one_over_the_budget_cut_the_last_value(self, unit):
        groups = self._filling("e", unit, extra="x")

        params = filter_groups_params(groups)

        assert len(_listed_resource_ids(params)) == len(groups[0]["filters"]) - 1

    @pytest.mark.parametrize(
        "unit, written",
        [
            pytest.param(BMP_CHAR, 6, id="bmp"),
            pytest.param(ASTRAL_CHAR, 12, id="astral"),
            pytest.param(CONTROL_CHAR, 6, id="control"),
            pytest.param(QUOTE, 2, id="quote"),
            pytest.param(BACKSLASH, 2, id="backslash"),
        ],
    )
    def test_a_value_is_cut_for_its_written_length(self, unit, written):
        # Within the API's character limit, and past the budget only once
        # written: with the one-character event type, one character over.
        value = unit * ((MAX_LISTED_TEXT_CHARS - 1) // written + 1)
        assert len(value) <= RESOURCE_ID_MAX

        params = filter_groups_params([_group("e", value)])

        assert _listed_resource_ids(params) == []

    def test_an_escaped_event_type_counts_as_written(self):
        # 1024 characters, written as 6144: beside a 2049-character id the
        # record would list 3073 characters, but writes 8193.
        params = filter_groups_params([_group(BMP_CHAR * EVENT_TYPE_MAX, "r" * 2049)])

        assert _listed_resource_ids(params) == []


def _dead_letter(
    origin_queue="event-queue:orders", event_type="asset.updated", resource_id="/a/b"
) -> DecodedDeadLetter:
    return DecodedDeadLetter(
        reason="REASON_DELIVERY_LIMIT",
        origin_queue=origin_queue,
        delivery_count=1,
        dead_lettered_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        original_routing_keys=[],
        event_type=event_type,
        resource_id=resource_id,
        principal_identity="principal",
        body_size_bytes=1,
        undecodable_problem=None,
    )


def _entry(action, tag: int):
    return ManageDeadLetteredEventsRequest.ActionEntry(action=action, delivery_tag=tag)


class TestDeadLetterActionsParams:
    """Which entries are listed and counted, and what each carries."""

    @pytest.mark.parametrize(
        "entries",
        [
            pytest.param([], id="no-entry"),
            pytest.param([_entry(ACTION.ACTION_LEAVE, 1)], id="leave-only"),
            pytest.param([_entry(ACTION.ACTION_UNSPECIFIED, 1)], id="unspecified"),
            pytest.param([_entry(99, 1)], id="unknown"),
        ],
    )
    def test_a_message_with_no_replay_or_discard_returns_none(self, entries):
        assert dead_letter_actions_params(entries, held=None) is None

    def test_lists_replays_and_discards_in_order_and_counts_only_them(self):
        entries = [
            _entry(ACTION.ACTION_DISCARD, 1),
            _entry(ACTION.ACTION_LEAVE, 2),
            _entry(ACTION.ACTION_REPLAY, 3),
            _entry(99, 4),
        ]

        assert dead_letter_actions_params(entries, held=None) == {
            "actions": [
                {"action": "ACTION_DISCARD", "delivery_tag": 1},
                {"action": "ACTION_REPLAY", "delivery_tag": 3},
            ],
            "action_count": 2,
        }

    def test_a_held_dead_letter_adds_what_identifies_it(self):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)], held=lambda _tag: _dead_letter()
        )

        assert params["actions"] == [
            {
                "action": "ACTION_DISCARD",
                "delivery_tag": 1,
                "origin_queue": "event-queue:orders",
                "event_type": "asset.updated",
                "resource_id": "/a/b",
            }
        ]

    def test_held_is_asked_for_the_entry_tag(self):
        asked = []

        dead_letter_actions_params(
            [_entry(ACTION.ACTION_REPLAY, 7)], held=lambda tag: asked.append(tag)
        )

        assert asked == [7]

    def test_a_non_durable_origin_queue_is_redacted(self):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(origin_queue=NON_DURABLE_QUEUE_NAME),
        )

        assert params["actions"][0]["origin_queue"] == redact_queue_name(
            NON_DURABLE_QUEUE_NAME
        )

    def test_the_token_of_a_non_durable_origin_queue_is_not_listed(self):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(origin_queue=NON_DURABLE_QUEUE_NAME),
        )

        assert RECONNECT_TOKEN not in json.dumps(params)

    def test_an_undecodable_dead_letter_adds_its_origin_queue_only(self):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(event_type="", resource_id=""),
        )

        assert params["actions"][0] == {
            "action": "ACTION_DISCARD",
            "delivery_tag": 1,
            "origin_queue": "event-queue:orders",
        }

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"event_type": "e" * (EVENT_TYPE_MAX + 1)}, id="event-type"),
            pytest.param(
                {"resource_id": "r" * (RESOURCE_ID_MAX + 1)}, id="resource-id"
            ),
            pytest.param({"origin_queue": ""}, id="origin-queue-empty"),
        ],
    )
    def test_a_value_past_its_limit_or_empty_is_left_out(self, overrides):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(**overrides),
        )

        assert next(iter(overrides)) not in params["actions"][0]

    def test_a_tag_the_session_does_not_hold_lists_action_and_tag(self):
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)], held=lambda _tag: None
        )

        assert params["actions"] == [{"action": "ACTION_DISCARD", "delivery_tag": 1}]

    def test_a_failing_lookup_still_lists_action_and_tag(self):
        def _held(_tag):
            raise RuntimeError("the tracker broke")

        params = dead_letter_actions_params([_entry(ACTION.ACTION_DISCARD, 1)], _held)

        assert params["actions"] == [{"action": "ACTION_DISCARD", "delivery_tag": 1}]

    def test_an_entry_without_a_tag_ends_the_reading_without_raising(self):
        entries = [
            _entry(ACTION.ACTION_DISCARD, 1),
            SimpleNamespace(action=ACTION.ACTION_DISCARD),
        ]

        params = dead_letter_actions_params(entries, held=None)

        assert params == {
            "actions": [{"action": "ACTION_DISCARD", "delivery_tag": 1}],
            "action_count": 2,
        }


class TestDeadLetterActionsParamsCaps:
    """The count cap and the text budget cut the list; the count stays a total."""

    def test_more_actions_than_the_cap_lists_the_first(self):
        count = MAX_LISTED_DEAD_LETTER_ACTIONS + 1
        entries = [_entry(ACTION.ACTION_DISCARD, tag) for tag in range(count)]

        params = dead_letter_actions_params(entries, held=None)

        assert [a["delivery_tag"] for a in params["actions"]] == list(
            range(MAX_LISTED_DEAD_LETTER_ACTIONS)
        )

    def test_more_actions_than_the_cap_counts_them_all(self):
        count = MAX_LISTED_DEAD_LETTER_ACTIONS + 1
        entries = [_entry(ACTION.ACTION_DISCARD, tag) for tag in range(count)]

        params = dead_letter_actions_params(entries, held=None)

        assert params["action_count"] == count

    def test_details_exactly_at_the_budget_are_listed(self):
        origin_queue = "q" * (MAX_LISTED_TEXT_CHARS - 2)

        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(origin_queue, "e", "r"),
        )

        assert params["actions"][0]["origin_queue"] == origin_queue

    def test_details_one_over_the_budget_are_cut(self):
        origin_queue = "q" * (MAX_LISTED_TEXT_CHARS - 1)

        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter(origin_queue, "e", "r"),
        )

        assert params == {"actions": [], "action_count": 1}

    def test_details_past_the_budget_as_written_are_cut(self):
        # 1366 characters of resource id, within the API's limit, written as
        # 8196: past the budget only once escaped.
        params = dead_letter_actions_params(
            [_entry(ACTION.ACTION_DISCARD, 1)],
            held=lambda _tag: _dead_letter("q", "e", BMP_CHAR * 1366),
        )

        assert params == {"actions": [], "action_count": 1}

    def test_after_the_cut_a_short_entry_is_not_listed(self):
        details = {1: _dead_letter("q" * MAX_LISTED_TEXT_CHARS, "e", "r"), 2: None}
        entries = [
            _entry(ACTION.ACTION_DISCARD, 1),
            _entry(ACTION.ACTION_DISCARD, 2),
        ]

        params = dead_letter_actions_params(entries, held=details.get)

        assert params == {"actions": [], "action_count": 2}

    def test_the_budget_spans_entries(self):
        half = "q" * (MAX_LISTED_TEXT_CHARS // 2 - 2)
        entries = [_entry(ACTION.ACTION_DISCARD, tag) for tag in (1, 2, 3)]

        params = dead_letter_actions_params(
            entries, held=lambda _tag: _dead_letter(half, "e", "r")
        )

        assert (
            [a["delivery_tag"] for a in params["actions"]],
            params["action_count"],
        ) == (
            [1, 2],
            3,
        )
