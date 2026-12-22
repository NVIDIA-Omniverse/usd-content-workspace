# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import dataclasses
from types import SimpleNamespace

import pytest

from notification_common.access_log import hooks
from notification_common.access_log.hooks import AccessLogHooks, ParamsInput

#: A value an extractor's exception quotes, which must never reach the logs.
SECRET = "sentinel-secret-value"
COLLECTION_FIELDS = [
    "redacted_params",
    "excluded_paths",
    "excluded_methods",
    "published_operations",
]
MAPPING_FIELDS = ["operation_names", "params_extractors", "item_limits"]
#: The params of three items, each carrying a key that redaction must remove.
ITEMS = [
    {"kind": "a", "token": SECRET},
    {"kind": "b", "token": SECRET},
    {"kind": "c", "token": SECRET},
]
#: ``ITEMS`` as ``combined_params`` records them, with ``token`` redacted.
REDACTED_ITEMS = ({"kind": "a"}, {"kind": "b"}, {"kind": "c"})
#: What ``combined_params`` returns when it records one record of ``{}``.
EMPTY = hooks.CallParams(({},), indexed=False)


def _params(
    access_log_hooks, operation="op", default_params=None, message=None, body=None
):
    """Run ``request_params`` for a REST call with the given hooks."""
    return hooks.request_params(
        access_log_hooks, "REST", operation, default_params or {}, message, body=body
    )


def _combined(
    access_log_hooks, operation="op", default_params=None, message=None, body=None
):
    """Run ``combined_params`` for a REST call with the given hooks."""
    return hooks.combined_params(
        access_log_hooks, "REST", operation, default_params or {}, message, body=body
    )


def _unwinding_hooks(result, limit=5, **kwargs):
    """
    Return hooks whose ``op`` extractor returns ``result``.

    ``op`` has an ``item_limits`` entry of ``limit``, or none when it is None.
    """
    limits = {} if limit is None else {"op": limit}
    return AccessLogHooks(
        params_extractors={"op": lambda _: result}, item_limits=limits, **kwargs
    )


class TestAccessLogHooks:
    class TestFields:
        """The public field names, which services construct the hooks with."""

        def test_field_names_are_stable(self):
            assert [field.name for field in dataclasses.fields(AccessLogHooks)] == [
                "operation_names",
                "params_extractors",
                "redacted_params",
                "excluded_paths",
                "excluded_methods",
                "item_limits",
                "published_operations",
            ]

        def test_fields_are_keyword_only(self):
            with pytest.raises(TypeError):
                AccessLogHooks({"a": "b"})

        def test_defaults_are_empty(self):
            assert AccessLogHooks() == AccessLogHooks(
                operation_names={},
                params_extractors={},
                redacted_params=(),
                excluded_paths=(),
                excluded_methods=(),
                item_limits={},
                published_operations=(),
            )

        def test_is_immutable(self):
            with pytest.raises(dataclasses.FrozenInstanceError):
                AccessLogHooks().redacted_params = ("token",)

    class TestPostInit:
        def test_mapping_is_copied(self):
            names = {"publish_event": "publish"}
            access_log_hooks = AccessLogHooks(operation_names=names)
            names["publish_event"] = "changed"

            assert access_log_hooks.operation_names["publish_event"] == "publish"

        def test_mapping_is_read_only(self):
            access_log_hooks = AccessLogHooks(operation_names={"a": "b"})

            with pytest.raises(TypeError):
                access_log_hooks.operation_names["a"] = "c"

        @pytest.mark.parametrize("name", COLLECTION_FIELDS)
        def test_collection_becomes_a_frozenset(self, name):
            access_log_hooks = AccessLogHooks(**{name: ["a", "b", "a"]})

            assert getattr(access_log_hooks, name) == frozenset({"a", "b"})

        @pytest.mark.parametrize("name", COLLECTION_FIELDS)
        @pytest.mark.parametrize("value", ["token", b"token"], ids=["str", "bytes"])
        def test_bare_string_collection_is_refused(self, name, value):
            with pytest.raises(TypeError):
                AccessLogHooks(**{name: value})

        @pytest.mark.parametrize("name", COLLECTION_FIELDS)
        def test_collection_of_non_strings_is_refused(self, name):
            with pytest.raises(TypeError):
                AccessLogHooks(**{name: ["a", 1]})

        @pytest.mark.parametrize("name", MAPPING_FIELDS)
        def test_non_mapping_is_refused(self, name):
            with pytest.raises(TypeError):
                AccessLogHooks(**{name: [("a", "b")]})

        @pytest.mark.parametrize(
            "names",
            [{1: "b"}, {"a": 1}, {"a": None}],
            ids=["non-str-key", "non-str-value", "none-value"],
        )
        def test_non_string_name_is_refused(self, names):
            with pytest.raises(TypeError):
                AccessLogHooks(operation_names=names)

        @pytest.mark.parametrize(
            "names", [{"": "b"}, {"a": ""}], ids=["empty-key", "empty-value"]
        )
        def test_empty_name_is_refused(self, names):
            with pytest.raises(ValueError):
                AccessLogHooks(operation_names=names)

        def test_non_callable_extractor_is_refused(self):
            with pytest.raises(TypeError):
                AccessLogHooks(params_extractors={"op": {"a": 1}})

        def test_item_limits_are_copied(self):
            limits = {"op": 2}
            access_log_hooks = AccessLogHooks(
                params_extractors={"op": lambda _: []}, item_limits=limits
            )
            limits["op"] = 99

            assert access_log_hooks.item_limits == {"op": 2}

        def test_item_limits_are_read_only(self):
            access_log_hooks = _unwinding_hooks([], limit=2)

            with pytest.raises(TypeError):
                access_log_hooks.item_limits["op"] = 3

        @pytest.mark.parametrize(
            "limits",
            [{1: 2}, {"op": "2"}, {"op": 2.0}, {"op": True}],
            ids=["non-str-key", "str-value", "float-value", "bool-value"],
        )
        def test_item_limit_that_is_not_str_to_int_is_refused(self, limits):
            with pytest.raises(TypeError):
                AccessLogHooks(
                    params_extractors={"op": lambda _: {}}, item_limits=limits
                )

        @pytest.mark.parametrize("limit", [0, -1])
        def test_item_limit_below_one_is_refused(self, limit):
            with pytest.raises(ValueError):
                _unwinding_hooks([], limit=limit)

        def test_item_limit_without_an_extractor_is_refused(self):
            with pytest.raises(ValueError, match="no params extractor"):
                AccessLogHooks(item_limits={"op": 2})

    class TestPublishedOperations:
        """
        The names ``published_operations`` accepts, and its cross-check.

        That it is frozen, copied, and refuses a bare ``str`` is covered with
        the other collection fields in ``TestPostInit``.
        """

        @pytest.mark.parametrize(
            "name, message",
            [
                ("", "must not hold an empty name"),
                ("a,b", "entry 'a,b' contains a comma"),
                (" op", "entry ' op' has leading or trailing whitespace"),
                ("op\t", "entry 'op\\\\t' has leading or trailing whitespace"),
            ],
            ids=["empty", "comma", "leading-space", "trailing-tab"],
        )
        def test_malformed_name_is_refused_naming_it(self, name, message):
            with pytest.raises(ValueError, match=message):
                AccessLogHooks(published_operations={"other", name})

        @pytest.mark.parametrize(
            "kwargs, field",
            [
                ({"operation_names": {"PublishEvent": "stray"}}, "operation_names"),
                ({"params_extractors": {"stray": dict}}, "params_extractors"),
            ],
            ids=["rename-value", "extractor-key"],
        )
        def test_stray_name_is_refused_naming_its_field(self, kwargs, field):
            with pytest.raises(
                ValueError,
                match=f"^{field} uses the operation name 'stray', which "
                "published_operations does not list$",
            ):
                AccessLogHooks(published_operations={"published"}, **kwargs)

        def test_stray_item_limits_key_is_refused(self):
            # An item_limits key needs an extractor under the same name, so the
            # stray name is also an extractor key, which is checked first.
            with pytest.raises(ValueError, match="'stray'"):
                AccessLogHooks(
                    params_extractors={"published": dict, "stray": dict},
                    item_limits={"stray": 2},
                    published_operations={"published"},
                )

        @pytest.mark.parametrize(
            "kwargs",
            [
                {"operation_names": {"PublishEvent": "stray"}},
                {"params_extractors": {"stray": dict}},
                {"params_extractors": {"stray": dict}, "item_limits": {"stray": 2}},
            ],
            ids=["rename-value", "extractor-key", "item-limits-key"],
        )
        def test_stray_name_is_accepted_when_the_set_is_empty(self, kwargs):
            assert AccessLogHooks(**kwargs).published_operations == frozenset()

        def test_first_stray_name_in_sorted_order_is_named(self):
            with pytest.raises(ValueError, match="'alpha'"):
                AccessLogHooks(
                    operation_names={"A": "zulu", "B": "alpha"},
                    published_operations={"published"},
                )

        def test_rename_key_need_not_be_published(self):
            access_log_hooks = AccessLogHooks(
                operation_names={"publish_event": "publish"},
                published_operations={"publish"},
            )

            assert access_log_hooks.published_operations == frozenset({"publish"})

        def test_every_used_name_published_is_accepted(self):
            access_log_hooks = AccessLogHooks(
                operation_names={"get_event": "event"},
                params_extractors={"event": dict, "batch": dict},
                item_limits={"batch": 5},
                published_operations=["event", "batch", "other"],
            )

            assert access_log_hooks.published_operations == frozenset(
                {"event", "batch", "other"}
            )


class TestParamsInput:
    def test_field_names_are_stable(self):
        assert [field.name for field in dataclasses.fields(ParamsInput)] == [
            "transport",
            "operation",
            "default_params",
            "message",
            "body",
        ]

    def test_body_defaults_to_none(self):
        assert ParamsInput("REST", "op", {}, None).body is None

    def test_four_positional_arguments_still_construct_it(self):
        assert ParamsInput("gRPC", "op", {}, b"m") == ParamsInput(
            transport="gRPC",
            operation="op",
            default_params={},
            message=b"m",
            body=None,
        )

    def test_is_immutable(self):
        params_input = ParamsInput("REST", "op", {}, None)

        with pytest.raises(dataclasses.FrozenInstanceError):
            params_input.operation = "other"


class TestResolveAccessLogHooks:
    def test_none_is_the_library_defaults(self):
        assert hooks.resolve_access_log_hooks(None) == AccessLogHooks()

    def test_hooks_are_returned_as_given(self):
        access_log_hooks = AccessLogHooks(excluded_paths={"/x"})

        assert hooks.resolve_access_log_hooks(access_log_hooks) is access_log_hooks

    def test_anything_else_is_refused(self):
        with pytest.raises(TypeError, match="AccessLogHooks or None, not dict"):
            hooks.resolve_access_log_hooks({"excluded_paths": ["/x"]})


class TestGrpcDefaultOperationName:
    @pytest.mark.parametrize(
        "method, name",
        [
            ("/pkg.Service/PublishEvent", "publish_event"),
            ("/pkg.Service/BatchPublishEvents", "batch_publish_events"),
            ("/pkg.Service/GetHTTPStatus", "get_http_status"),
            ("/pkg.Service/GetV2Events", "get_v2_events"),
            ("/pkg.Service/Ping", "ping"),
        ],
    )
    def test_is_the_snake_case_of_the_method_name(self, method, name):
        assert hooks.grpc_default_operation_name(method) == name


class TestRestDefaultOperationName:
    def test_operation_id_comes_first(self):
        route = SimpleNamespace(operation_id="getEvent", name="get_event")

        assert hooks.rest_default_operation_name(route) == "getEvent"

    @pytest.mark.parametrize("operation_id", [None, ""], ids=["none", "empty"])
    def test_falls_back_to_the_name(self, operation_id):
        route = SimpleNamespace(operation_id=operation_id, name="get_event")

        assert hooks.rest_default_operation_name(route) == "get_event"

    def test_never_uses_the_unique_id(self):
        route = SimpleNamespace(
            operation_id=None, name=None, unique_id="get_event_api_v1_events_get"
        )

        assert hooks.rest_default_operation_name(route) is None


class TestReportedOperationName:
    def test_renamed_default_reports_the_new_name(self):
        access_log_hooks = AccessLogHooks(operation_names={"get_event": "event"})

        assert hooks.reported_operation_name("get_event", access_log_hooks) == "event"

    def test_other_default_is_kept(self):
        access_log_hooks = AccessLogHooks(operation_names={"get_event": "event"})

        assert hooks.reported_operation_name("list", access_log_hooks) == "list"

    def test_no_default_stays_none(self):
        assert hooks.reported_operation_name(None, AccessLogHooks()) is None


class TestRequestParams:
    def test_default_params_without_an_extractor(self):
        assert _params(AccessLogHooks(), default_params={"eid": "e"}) == {"eid": "e"}

    def test_extractor_receives_the_call(self):
        received = []

        def extractor(params_input):
            received.append(params_input)
            return {}

        _params(
            AccessLogHooks(params_extractors={"op": extractor}),
            default_params={"eid": "e"},
            message=b"m",
        )

        assert received == [ParamsInput("REST", "op", {"eid": "e"}, b"m")]

    def test_extractor_cannot_change_the_default_params(self):
        default_params = {"eid": "e"}

        def extractor(params_input):
            params_input.default_params["eid"] = "changed"
            return {}

        _params(
            AccessLogHooks(params_extractors={"op": extractor}),
            default_params=default_params,
        )

        assert default_params == {"eid": "e"}

    def test_extractor_result_replaces_the_default(self):
        access_log_hooks = AccessLogHooks(
            params_extractors={"op": lambda _: {"kind": "k"}}
        )

        assert _params(access_log_hooks, default_params={"eid": "e"}) == {"kind": "k"}

    def test_extractor_of_another_operation_is_not_used(self):
        access_log_hooks = AccessLogHooks(
            params_extractors={"other": lambda _: {"kind": "k"}}
        )

        assert _params(access_log_hooks, default_params={"eid": "e"}) == {"eid": "e"}

    def test_unknown_operation_uses_the_default(self):
        access_log_hooks = AccessLogHooks(
            params_extractors={"op": lambda _: {"kind": "k"}}
        )

        assert _params(
            access_log_hooks, operation=None, default_params={"eid": "e"}
        ) == {"eid": "e"}

    def test_redaction_removes_default_keys(self):
        access_log_hooks = AccessLogHooks(redacted_params={"token"})

        assert _params(
            access_log_hooks, default_params={"eid": "e", "token": SECRET}
        ) == {"eid": "e"}

    def test_redaction_applies_to_the_extractor_result(self):
        access_log_hooks = AccessLogHooks(
            params_extractors={"op": lambda _: {"kind": "k", "token": SECRET}},
            redacted_params={"token"},
        )

        assert _params(access_log_hooks) == {"kind": "k"}

    def test_raising_extractor_gives_empty_params(self):
        def extractor(_):
            raise ValueError(SECRET)

        assert _params(AccessLogHooks(params_extractors={"op": extractor})) == {}

    def test_raising_extractor_warns_with_the_class_only(self, extractor_warnings):
        def extractor(_):
            raise ValueError(SECRET)

        _params(AccessLogHooks(params_extractors={"op": extractor}))

        (message,) = extractor_warnings()
        assert ("ValueError" in message, SECRET in message) == (True, False)

    # A list of non-mappings, and a list of mappings that combined_params would
    # unwind: an opening record never unwinds, so both are refused.
    @pytest.mark.parametrize(
        "result", [[SECRET], ITEMS], ids=["list-of-str", "list-of-mappings"]
    )
    def test_list_result_gives_empty_params(self, result):
        assert _params(_unwinding_hooks(result)) == {}

    @pytest.mark.parametrize(
        "result", [[SECRET], ITEMS], ids=["list-of-str", "list-of-mappings"]
    )
    def test_list_result_warns_with_its_type_only(self, extractor_warnings, result):
        _params(_unwinding_hooks(result))

        assert extractor_warnings() == [
            "The access-log params extractor for operation 'op' returned list, "
            "not a mapping; recording empty params"
        ]

    def test_body_is_passed_to_the_extractor(self):
        received = []

        def extractor(params_input):
            received.append(params_input.body)
            return {}

        _params(AccessLogHooks(params_extractors={"op": extractor}), body=b"{}")

        assert received == [b"{}"]


class TestCombinedParams:
    def test_without_an_extractor_is_the_redacted_default_unindexed(self):
        result = _combined(
            AccessLogHooks(redacted_params={"token"}),
            default_params={"eid": "e", "token": SECRET},
        )

        assert result == hooks.CallParams(({"eid": "e"},), indexed=False)

    def test_unknown_operation_is_the_default_unindexed(self):
        result = _combined(
            _unwinding_hooks(ITEMS), operation=None, default_params={"eid": "e"}
        )

        assert result == hooks.CallParams(({"eid": "e"},), indexed=False)

    def test_mapping_is_one_redacted_unindexed_record(self):
        result = _combined(
            _unwinding_hooks({"kind": "k", "token": SECRET}, redacted_params={"token"})
        )

        assert result == hooks.CallParams(({"kind": "k"},), indexed=False)

    @pytest.mark.parametrize("container", [list, tuple])
    def test_sequence_unwinds_into_indexed_redacted_items(self, container):
        result = _combined(
            _unwinding_hooks(container(ITEMS), redacted_params={"token"})
        )

        assert result == hooks.CallParams(REDACTED_ITEMS, indexed=True)

    def test_single_item_is_still_indexed(self):
        result = _combined(_unwinding_hooks([{"kind": "a"}]))

        assert result == hooks.CallParams(({"kind": "a"},), indexed=True)

    def test_empty_sequence_is_one_unindexed_record_of_empty_params(self):
        assert _combined(_unwinding_hooks([])) == EMPTY

    def test_empty_sequence_logs_no_warning(self, extractor_warnings):
        _combined(_unwinding_hooks([]))

        assert extractor_warnings() == []

    def test_items_beyond_the_limit_are_dropped(self):
        result = _combined(_unwinding_hooks(ITEMS, limit=2, redacted_params={"token"}))

        assert result == hooks.CallParams(REDACTED_ITEMS[:2], indexed=True)

    def test_items_beyond_the_limit_are_never_checked(self, extractor_warnings):
        _combined(_unwinding_hooks([*ITEMS[:2], SECRET], limit=2))

        assert extractor_warnings() == []

    def test_sequence_without_an_item_limit_gives_empty_params(self):
        assert _combined(_unwinding_hooks(ITEMS, limit=None)) == EMPTY

    def test_sequence_without_an_item_limit_warns(self, extractor_warnings):
        _combined(_unwinding_hooks(ITEMS, limit=None))

        assert extractor_warnings() == [
            "The access-log params extractor for operation 'op' returned a "
            "sequence, but item_limits has no entry for it; recording empty params"
        ]

    def test_sequence_holding_a_non_mapping_gives_empty_params(self):
        assert _combined(_unwinding_hooks([ITEMS[0], SECRET])) == EMPTY

    def test_sequence_holding_a_non_mapping_warns_with_its_type_only(
        self, extractor_warnings
    ):
        _combined(_unwinding_hooks([ITEMS[0], SECRET]))

        (message,) = extractor_warnings()
        assert ("holding str" in message, SECRET in message) == (True, False)

    @pytest.mark.parametrize(
        "result",
        [
            SECRET,
            SECRET.encode(),
            bytearray(SECRET.encode()),
            memoryview(SECRET.encode()),
        ],
        ids=["str", "bytes", "bytearray", "memoryview"],
    )
    def test_character_or_byte_sequence_never_unwinds(self, extractor_warnings, result):
        # Each of these is a Sequence; only the explicit exclusion gives this
        # WARNING, which names the returned type rather than an item's.
        outcome = _combined(_unwinding_hooks(result))

        (message,) = extractor_warnings()
        assert (
            outcome,
            f"returned {type(result).__name__}, not a mapping or a sequence" in message,
            SECRET in message,
        ) == (EMPTY, True, False)

    def test_other_result_gives_empty_params_and_warns(self, extractor_warnings):
        outcome = _combined(_unwinding_hooks(42))

        assert (outcome, extractor_warnings()) == (
            EMPTY,
            [
                "The access-log params extractor for operation 'op' returned int, "
                "not a mapping or a sequence of mappings; recording empty params"
            ],
        )

    def test_raising_extractor_gives_empty_params(self):
        def extractor(_):
            raise ValueError(SECRET)

        assert _combined(AccessLogHooks(params_extractors={"op": extractor})) == EMPTY

    def test_raising_extractor_warns_with_the_class_only(self, extractor_warnings):
        def extractor(_):
            raise ValueError(SECRET)

        _combined(AccessLogHooks(params_extractors={"op": extractor}))

        (message,) = extractor_warnings()
        assert ("ValueError" in message, SECRET in message) == (True, False)

    def test_extractor_receives_the_call_and_its_body(self):
        received = []

        def extractor(params_input):
            received.append(params_input)
            return {}

        _combined(
            AccessLogHooks(params_extractors={"op": extractor}),
            default_params={"eid": "e"},
            body=b'{"events": []}',
        )

        assert received == [
            ParamsInput("REST", "op", {"eid": "e"}, None, body=b'{"events": []}')
        ]
