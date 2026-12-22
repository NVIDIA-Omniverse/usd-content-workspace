# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The header-forwarding module: the effective list, the two capture functions,
the forwarded-headers context, and the headers of an Omniverse-bound call.

Trace context is checked against spans from a real SDK provider, whose span
contexts are valid, so the W3C propagator has something to inject.
"""

import asyncio
import base64
import contextlib
import contextvars
from types import MappingProxyType

import pytest
from multidict import CIMultiDict
from opentelemetry import baggage, context, propagate, trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, TraceState
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

from notification_common import header_forwarding
from notification_common.header_forwarding import (
    NEVER_FORWARDED_HEADERS,
    capture_grpc_metadata,
    capture_rest_headers,
    forward_header_names,
    omniverse_call_headers,
    reset_captured_headers,
    set_captured_headers,
    snapshot_forwarded_headers,
    use_forwarded_headers,
)
from tests.conftest import (
    CAPTURED_AUTHORIZATION,
    FORWARDED_HEADER,
    FORWARDED_VALUE,
    traceparent_of,
)

#: A second listed header, used where a test needs two.
OTHER_HEADER = "x-forwarded-for"
#: A listed gRPC binary header.
BINARY_HEADER = "x-trace-bin"
#: A header that no test lists.
UNLISTED_HEADER = "x-unlisted"
#: Bytes that are not valid UTF-8.
NOT_UTF8 = b"\xff\xfe"

#: The remote parent of ``span_with_tracestate``, and the tracestate it carries.
REMOTE_TRACE_ID = 0x4BF92F3577B34DA6A3CE929D0E0E4736
REMOTE_SPAN_ID = 0x00F067AA0BA902B7
TRACESTATE = "vendor=value"

#: W3C headers a caller passes itself, distinct from any span in these tests.
CALLER_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
CALLER_TRACESTATE = "caller=own"


@pytest.fixture
def two_listed(forward_headers):
    """List ``FORWARDED_HEADER`` and then ``OTHER_HEADER``."""
    forward_headers(f"{FORWARDED_HEADER},{OTHER_HEADER}")


@pytest.fixture
def span_with_tracestate(sdk_tracer):
    """
    Return a context manager that makes a span with a tracestate current.

    The span is a child of a sampled remote parent carrying ``TRACESTATE``,
    so W3C propagation writes both ``traceparent`` and ``tracestate`` for it.
    """
    parent = NonRecordingSpan(
        SpanContext(
            trace_id=REMOTE_TRACE_ID,
            span_id=REMOTE_SPAN_ID,
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
            trace_state=TraceState([("vendor", "value")]),
        )
    )

    @contextlib.contextmanager
    def _enter():
        with sdk_tracer.start_as_current_span(
            "serving", context=trace.set_span_in_context(parent)
        ) as span:
            yield span

    return _enter


@pytest.fixture
def forwarded(forwarded_header_listed):
    """Return a context manager applying ``FORWARDED_HEADER: FORWARDED_VALUE``."""
    return lambda: use_forwarded_headers({FORWARDED_HEADER: FORWARDED_VALUE})


class TestForwardHeaderNames:
    @pytest.mark.parametrize(
        "name",
        [
            "Authorization",
            "PROXY-AUTHORIZATION",
            "Cookie",
            "Set-Cookie",
            "TRACEPARENT",
            "TraceState",
        ],
    )
    def test_drops_a_never_forwarded_name_in_any_case(self, forward_headers, name):
        forward_headers(f"{FORWARDED_HEADER},{name}")

        assert forward_header_names() == (FORWARDED_HEADER,)

    def test_never_forwarded_set_is_the_credentials_and_w3c_headers(self):
        assert NEVER_FORWARDED_HEADERS == {
            "authorization",
            "proxy-authorization",
            "cookie",
            "set-cookie",
            "traceparent",
            "tracestate",
        }

    def test_warns_once_naming_each_dropped_header(
        self, forward_headers, logger_warnings
    ):
        forward_headers(f"Authorization,{FORWARDED_HEADER},TRACEPARENT")

        forward_header_names()

        assert [
            ("authorization" in message, "traceparent" in message)
            for message in logger_warnings(header_forwarding.__name__)
        ] == [(True, False), (False, True)]

    def test_keeps_every_other_name(self, forward_headers):
        # No broader deny-list: headers another service's deny-list would drop
        # are forwarded when listed.
        forward_headers("x-forwarded-for,user-agent")

        assert forward_header_names() == ("x-forwarded-for", "user-agent")

    def test_is_empty_by_default(self):
        assert forward_header_names() == ()

    def test_returns_the_same_object_again(self, forwarded_header_listed):
        assert forward_header_names() is forward_header_names()

    def test_warns_only_on_the_first_call(self, forward_headers, logger_warnings):
        forward_headers("cookie")

        forward_header_names()
        forward_header_names()

        assert len(logger_warnings(header_forwarding.__name__)) == 1


class TestCaptureRestHeaders:
    @pytest.fixture(autouse=True)
    def listed(self, two_listed):
        pass

    def test_joins_a_repeated_header_in_arrival_order(self):
        captured = capture_rest_headers(
            [(OTHER_HEADER.encode(), b"10.0.0.1"), (OTHER_HEADER.encode(), b"10.0.0.2")]
        )

        assert captured == {OTHER_HEADER: "10.0.0.1, 10.0.0.2"}

    def test_forwards_an_empty_value(self):
        assert capture_rest_headers([(FORWARDED_HEADER.encode(), b"")]) == {
            FORWARDED_HEADER: ""
        }

    def test_keeps_a_utf8_value_verbatim(self):
        assert capture_rest_headers([(FORWARDED_HEADER.encode(), b"caf\xc3\xa9")]) == {
            FORWARDED_HEADER: "café"
        }

    def test_leaves_out_a_value_that_is_not_utf8(self):
        assert capture_rest_headers([(FORWARDED_HEADER.encode(), NOT_UTF8)]) == {}

    @pytest.mark.parametrize(
        "values",
        [[b"10.0.0.1", NOT_UTF8], [NOT_UTF8, b"10.0.0.1"]],
        ids=["bad-last", "bad-first"],
    )
    def test_one_bad_occurrence_leaves_out_the_whole_header(self, values):
        # Dropping only the bad occurrence would forward an altered value.
        headers = [(OTHER_HEADER.encode(), value) for value in values]
        headers.append((FORWARDED_HEADER.encode(), FORWARDED_VALUE.encode()))

        assert capture_rest_headers(headers) == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_ignores_an_unlisted_header(self):
        assert capture_rest_headers([(UNLISTED_HEADER.encode(), b"value")]) == {}

    def test_matches_a_name_in_any_case(self):
        assert capture_rest_headers([(b"X-REQUEST-ID", FORWARDED_VALUE.encode())]) == {
            FORWARDED_HEADER: FORWARDED_VALUE
        }

    def test_keys_follow_the_configured_order(self):
        captured = capture_rest_headers(
            [(OTHER_HEADER.encode(), b"10.0.0.1"), (FORWARDED_HEADER.encode(), b"id")]
        )

        assert list(captured) == [FORWARDED_HEADER, OTHER_HEADER]

    def test_never_captures_a_listed_credential(self, forward_headers):
        forward_headers(f"authorization,{FORWARDED_HEADER}")

        assert capture_rest_headers([(b"authorization", b"Bearer token")]) == {}

    def test_result_is_read_only(self):
        captured = capture_rest_headers([(FORWARDED_HEADER.encode(), b"id")])

        with pytest.raises(TypeError):
            captured[FORWARDED_HEADER] = "changed"  # type: ignore[index]


class TestCaptureGrpcMetadata:
    @pytest.fixture(autouse=True)
    def listed(self, forward_headers):
        forward_headers(f"{FORWARDED_HEADER},{OTHER_HEADER},{BINARY_HEADER}")

    @pytest.mark.parametrize("metadata", [None, ()], ids=["none", "empty"])
    def test_no_metadata_captures_nothing(self, metadata):
        assert capture_grpc_metadata(metadata) == {}

    def test_joins_a_repeated_key_in_arrival_order(self):
        captured = capture_grpc_metadata(
            [(OTHER_HEADER, "10.0.0.1"), (OTHER_HEADER, "10.0.0.2")]
        )

        assert captured == {OTHER_HEADER: "10.0.0.1, 10.0.0.2"}

    def test_forwards_an_empty_value(self):
        assert capture_grpc_metadata([(FORWARDED_HEADER, "")]) == {FORWARDED_HEADER: ""}

    def test_forwards_a_binary_value_as_base64(self):
        raw = b"\x00\xff\x10"

        assert capture_grpc_metadata([(BINARY_HEADER, raw)]) == {
            BINARY_HEADER: base64.b64encode(raw).decode("ascii")
        }

    def test_ignores_an_unlisted_key(self):
        assert capture_grpc_metadata([(UNLISTED_HEADER, "value")]) == {}

    def test_matches_a_key_in_any_case(self):
        assert capture_grpc_metadata([("X-REQUEST-ID", FORWARDED_VALUE)]) == {
            FORWARDED_HEADER: FORWARDED_VALUE
        }

    def test_keys_follow_the_configured_order(self):
        captured = capture_grpc_metadata(
            [(OTHER_HEADER, "10.0.0.1"), (FORWARDED_HEADER, "id")]
        )

        assert list(captured) == [FORWARDED_HEADER, OTHER_HEADER]

    # grpc-python hands a non-binary key's value over as str, so the bytes
    # cases below cannot arise through a real server; they pin the fallback.

    def test_decodes_a_bytes_value_on_a_text_key(self):
        assert capture_grpc_metadata([(FORWARDED_HEADER, b"id")]) == {
            FORWARDED_HEADER: "id"
        }

    @pytest.mark.parametrize(
        "values",
        [["10.0.0.1", NOT_UTF8], [NOT_UTF8, "10.0.0.1"]],
        ids=["bad-last", "bad-first"],
    )
    def test_a_bytes_value_that_is_not_utf8_leaves_out_the_whole_key(self, values):
        metadata = [(OTHER_HEADER, value) for value in values]
        metadata.append((FORWARDED_HEADER, FORWARDED_VALUE))

        assert capture_grpc_metadata(metadata) == {FORWARDED_HEADER: FORWARDED_VALUE}


class TestSetCapturedHeaders:
    def test_makes_the_headers_current(self):
        headers = MappingProxyType({FORWARDED_HEADER: FORWARDED_VALUE})

        def _set_and_read():
            set_captured_headers(headers)
            return snapshot_forwarded_headers()

        assert contextvars.Context().run(_set_and_read) is headers


class TestResetCapturedHeaders:
    def test_restores_the_previous_headers(self):
        def _set_reset_and_read():
            token = set_captured_headers(MappingProxyType({FORWARDED_HEADER: "x"}))
            reset_captured_headers(token)
            return snapshot_forwarded_headers()

        assert contextvars.Context().run(_set_reset_and_read) == {}


class TestOmniverseCallHeaders:
    @pytest.fixture(autouse=True)
    def tracing_off(self, tracing):
        tracing(False)

    def test_is_empty_outside_a_request_with_tracing_off(self, forwarded_header_listed):
        assert omniverse_call_headers() == {}

    def test_returns_the_applied_headers(self, forwarded):
        with forwarded():
            assert omniverse_call_headers() == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_tracing_on_adds_the_current_spans_traceparent(self, tracing, sdk_tracer):
        tracing(True)

        with sdk_tracer.start_as_current_span("background") as span:
            headers = omniverse_call_headers()

        assert headers == {"traceparent": traceparent_of(span)}

    def test_tracing_on_adds_the_current_spans_tracestate(
        self, tracing, span_with_tracestate
    ):
        tracing(True)

        with span_with_tracestate():
            headers = omniverse_call_headers()

        assert headers["tracestate"] == TRACESTATE

    def test_tracing_on_without_a_span_adds_nothing(self, tracing):
        tracing(True)

        assert omniverse_call_headers() == {}

    def test_tracing_off_with_a_span_adds_nothing(self, sdk_tracer):
        with sdk_tracer.start_as_current_span("background"):
            assert omniverse_call_headers() == {}

    def test_never_adds_baggage_whatever_the_global_propagator(
        self, tracing, sdk_tracer
    ):
        # The global propagator is set to OTel's default, which does send
        # baggage, so the first element shows the test could tell the two apart.
        tracing(True)
        propagate.set_global_textmap(
            CompositePropagator(
                [TraceContextTextMapPropagator(), W3CBaggagePropagator()]
            )
        )
        token = context.attach(baggage.set_baggage("tenant", "acme"))
        try:
            with sdk_tracer.start_as_current_span("serving"):
                global_carrier = {}
                propagate.inject(global_carrier)
                headers = omniverse_call_headers()
        finally:
            context.detach(token)

        assert ("baggage" in global_carrier, "baggage" in headers) == (True, False)

    def test_returns_a_new_dict_every_call(self, forwarded):
        with forwarded():
            first = omniverse_call_headers()
            first["x-added"] = "by the caller"
            second = omniverse_call_headers()

        assert second == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_shared_call_context_adds_the_header_and_traceparent(
        self, omniverse_call_context
    ):
        # The negative tests elsewhere rely on this context being live.
        with omniverse_call_context() as span:
            headers = omniverse_call_headers()

        assert headers == {
            FORWARDED_HEADER: FORWARDED_VALUE,
            "traceparent": traceparent_of(span),
        }

    class TestCallerHeaders:
        @pytest.fixture(autouse=True)
        def tracing_on(self, tracing):
            tracing(True)

        def test_come_after_forwarded_and_injected_headers(self, forwarded, sdk_tracer):
            with forwarded(), sdk_tracer.start_as_current_span("serving"):
                headers = omniverse_call_headers({"Authorization": "Bearer own"})

            assert list(headers) == [FORWARDED_HEADER, "traceparent", "Authorization"]

        def test_authorization_passes_through_the_merge(self, forwarded, tracing):
            tracing(False)

            with forwarded():
                headers = omniverse_call_headers({"Authorization": "Bearer own"})

            assert headers == {
                FORWARDED_HEADER: FORWARDED_VALUE,
                "Authorization": "Bearer own",
            }

        def test_a_caller_header_wins_in_any_case_under_its_spelling(
            self, forwarded, tracing
        ):
            tracing(False)

            with forwarded():
                headers = omniverse_call_headers({"X-Request-Id": "own"})

            assert headers == {"X-Request-Id": "own"}

        def test_caller_authorization_replaces_a_captured_one(self, tracing):
            # The capture never holds a credential; this pins that the merge
            # alone would still keep the call's own Authorization.
            tracing(False)

            def _call():
                set_captured_headers(CAPTURED_AUTHORIZATION)
                return omniverse_call_headers({"Authorization": "Bearer own"})

            assert contextvars.Context().run(_call) == {"Authorization": "Bearer own"}

        def test_caller_header_replaces_a_captured_one_spelled_in_upper_case(
            self, tracing
        ):
            # Capture always lower-cases names; a context set directly need not.
            tracing(False)

            def _call():
                set_captured_headers({"AUTHORIZATION": "Bearer forwarded"})
                return omniverse_call_headers({"Authorization": "Bearer own"})

            assert contextvars.Context().run(_call) == {"Authorization": "Bearer own"}

        @pytest.mark.parametrize("own", [None, {}], ids=["none", "empty"])
        def test_none_or_empty_gives_forwarded_and_injected(
            self, forwarded, sdk_tracer, own
        ):
            with forwarded(), sdk_tracer.start_as_current_span("serving") as span:
                headers = omniverse_call_headers(own)

            assert headers == {
                FORWARDED_HEADER: FORWARDED_VALUE,
                "traceparent": traceparent_of(span),
            }

        @pytest.mark.parametrize(
            "own",
            [
                {"traceparent": CALLER_TRACEPARENT},
                {"tracestate": CALLER_TRACESTATE},
                {"traceparent": CALLER_TRACEPARENT, "tracestate": CALLER_TRACESTATE},
                {"TraceParent": CALLER_TRACEPARENT},
                {"TRACESTATE": CALLER_TRACESTATE},
            ],
            ids=[
                "traceparent",
                "tracestate",
                "both",
                "mixed-case-traceparent",
                "upper-case-tracestate",
            ],
        )
        def test_a_caller_w3c_header_owns_the_pair(
            self, forwarded, span_with_tracestate, own
        ):
            # The span has a tracestate, so nc would otherwise inject both.
            with forwarded(), span_with_tracestate():
                headers = omniverse_call_headers(own)

            assert headers == {FORWARDED_HEADER: FORWARDED_VALUE, **own}

        def test_a_multi_valued_mapping_contributes_its_first_value(
            self, forwarded, tracing
        ):
            tracing(False)

            with forwarded():
                headers = omniverse_call_headers(
                    CIMultiDict([("X-Tenant", "first"), ("X-Tenant", "second")])
                )

            assert headers == {FORWARDED_HEADER: FORWARDED_VALUE, "X-Tenant": "first"}


class TestSnapshotForwardedHeaders:
    def test_is_empty_outside_a_request(self):
        assert snapshot_forwarded_headers() == {}

    def test_returns_the_applied_headers(self, forwarded):
        with forwarded():
            assert snapshot_forwarded_headers() == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_holds_no_trace_context(self, forwarded, tracing, sdk_tracer):
        tracing(True)

        with forwarded(), sdk_tracer.start_as_current_span("serving"):
            assert snapshot_forwarded_headers() == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_is_read_only(self, forwarded):
        with forwarded():
            snapshot = snapshot_forwarded_headers()

        with pytest.raises(TypeError):
            snapshot[FORWARDED_HEADER] = "changed"  # type: ignore[index]


class TestUseForwardedHeaders:
    @pytest.mark.asyncio
    async def test_reapplies_a_snapshot_in_a_task_that_does_not_inherit(
        self, forwarded_header_listed, tracing
    ):
        tracing(False)

        async def _serving():
            set_captured_headers(
                capture_rest_headers(
                    [(FORWARDED_HEADER.encode(), FORWARDED_VALUE.encode())]
                )
            )
            return snapshot_forwarded_headers()

        async def _consumer(snapshot):
            with use_forwarded_headers(snapshot):
                return omniverse_call_headers()

        snapshot = await asyncio.create_task(_serving())
        headers = await asyncio.create_task(
            _consumer(snapshot), context=contextvars.Context()
        )

        assert headers == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_restores_the_previous_headers_on_exit(self, forwarded_header_listed):
        with use_forwarded_headers({FORWARDED_HEADER: "outer"}):
            with use_forwarded_headers({FORWARDED_HEADER: "inner"}):
                pass
            restored = snapshot_forwarded_headers()

        assert restored == {FORWARDED_HEADER: "outer"}

    def test_restores_the_previous_headers_on_an_exception(self, forwarded):
        with pytest.raises(RuntimeError):
            with forwarded():
                raise RuntimeError("handler failure")

        assert snapshot_forwarded_headers() == {}

    def test_drops_credentials_and_unlisted_names(self, forward_headers):
        forward_headers(f"{FORWARDED_HEADER},authorization")

        with use_forwarded_headers(
            {
                "Authorization": "Bearer token",
                UNLISTED_HEADER: "value",
                FORWARDED_HEADER: FORWARDED_VALUE,
            }
        ):
            assert snapshot_forwarded_headers() == {FORWARDED_HEADER: FORWARDED_VALUE}

    def test_stores_names_lower_cased_in_the_configured_order(self, two_listed):
        with use_forwarded_headers(
            {"X-Forwarded-For": "10.0.0.1", "X-Request-Id": "id"}
        ):
            assert list(snapshot_forwarded_headers().items()) == [
                (FORWARDED_HEADER, "id"),
                (OTHER_HEADER, "10.0.0.1"),
            ]

    def test_the_later_of_two_keys_differing_in_case_wins(
        self, forwarded_header_listed
    ):
        with use_forwarded_headers({"X-Request-Id": "first", "x-request-id": "second"}):
            assert snapshot_forwarded_headers() == {FORWARDED_HEADER: "second"}

    @pytest.mark.parametrize(
        "headers",
        [
            {1: "value"},
            {FORWARDED_HEADER: 1},
            {FORWARDED_HEADER.encode(): "value"},
            {FORWARDED_HEADER: b"value"},
        ],
        ids=["int-key", "int-value", "bytes-key", "bytes-value"],
    )
    def test_refuses_a_key_or_value_that_is_not_str(
        self, forwarded_header_listed, headers
    ):
        with pytest.raises(TypeError):
            with use_forwarded_headers(headers):
                pass

    def test_refusal_names_the_types_and_never_the_value(self, forwarded_header_listed):
        with pytest.raises(TypeError) as error:
            with use_forwarded_headers({FORWARDED_HEADER: b"secret-value"}):
                pass

        assert ("bytes" in str(error.value), "secret-value" in str(error.value)) == (
            True,
            False,
        )
