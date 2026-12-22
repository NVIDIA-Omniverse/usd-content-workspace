# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The REST routes validate queue ids and reconnect tokens as typed 422s, and what
the ``Last-Event-ID`` header does with filters on the way in.
"""

import json

import pytest

from notification_common.errors.errors import AuthenticationError
from tests.app.rest.routes.rest_calls import (
    AUTH_HEADER,
    NON_DURABLE_STREAM_PATH,
    request_create_durable_queue,
    request_delete_durable_queue,
    request_durable_stream,
    request_non_durable_stream_with_last_event_id,
    request_non_durable_stream_with_token,
    request_update_durable_queue,
)
from tests.fixtures.queue_id_bounds import (
    MALFORMED_QUEUE_IDS,
    MALFORMED_QUEUE_ID_IDS,
    MALFORMED_RECONNECT_TOKENS,
    MALFORMED_RECONNECT_TOKEN_IDS,
    MAX_LENGTH_RECONNECT_TOKEN,
    MAX_QUEUE_ID_LENGTH,
)

# Every REST route that takes a client-supplied queue_id, paired with the
# ``detail[0].loc`` a client reads to find out which parameter it got wrong.
# Both spellings appear: the two query-parameter routes and the two
# request-body routes.
QUEUE_ID_ROUTE_REQUESTS = {
    "stream_durable": (request_durable_stream, ["query", "queue_id"]),
    "create_queue": (request_create_durable_queue, ["body", "queue_id"]),
    "delete_queue": (request_delete_durable_queue, ["query", "queue_id"]),
    "update_queue": (request_update_durable_queue, ["body", "queue_id"]),
}


class TestQueueIdValidatedOnEveryDurableRoute:
    """
    Every REST route taking a client-supplied queue_id applies the shared
    pattern, and reports a violation as a typed 422.

    The byte-budget arithmetic behind ``QUEUE_ID_PATTERN`` only holds if
    ALL of them do -- a single unvalidated surface reintroduces over-long
    broker names, which die building the AMQP frame rather than at the
    broker. The REST half of that enforcement is declarative
    (``pattern=`` / ``max_length=`` on the parameter or model field), so
    what these pin is that the declaration is present on each route and
    reaches the client as the documented status.
    """

    @pytest.mark.parametrize(
        "make_request",
        [entry[0] for entry in QUEUE_ID_ROUTE_REQUESTS.values()],
        ids=list(QUEUE_ID_ROUTE_REQUESTS),
    )
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    def test_a_malformed_queue_id_returns_422(
        self, client, make_request, queue_id, override_authenticate
    ):
        override_authenticate()

        assert make_request(client, queue_id).status_code == 422

    @pytest.mark.parametrize(
        "make_request, expected_loc",
        QUEUE_ID_ROUTE_REQUESTS.values(),
        ids=list(QUEUE_ID_ROUTE_REQUESTS),
    )
    def test_the_422_body_names_the_queue_id_parameter(
        self, client, make_request, expected_loc, override_authenticate
    ):
        # The typed ``HTTPValidationError`` body, not a bare message: a
        # generated client reads ``loc`` to attribute the failure to the
        # field it sent, which differs by route between query and body.
        override_authenticate()

        response = make_request(client, "bad:id")

        assert response.json()["detail"][0]["loc"] == expected_loc

    @pytest.mark.parametrize(
        "make_request",
        [entry[0] for entry in QUEUE_ID_ROUTE_REQUESTS.values()],
        ids=list(QUEUE_ID_ROUTE_REQUESTS),
    )
    def test_a_maximum_length_queue_id_is_accepted(
        self,
        client,
        make_request,
        override_authenticate,
        stub_gated_route_bodies,
    ):
        # The other half: the bound accepts what it should, so a legal id
        # reaches the handler rather than being turned away one character
        # early.
        override_authenticate()

        response = make_request(client, "a" * MAX_QUEUE_ID_LENGTH)

        assert response.status_code == 200

    def test_a_refused_request_is_not_reported_as_a_bad_queue_id(
        self, client, capacity_guard_rejections, override_authenticate
    ):
        # Dependencies resolve before parameter validation, so a saturated
        # pod answers with the capacity status the client retries on --
        # not a 422 the client would treat as its own bug.
        override_authenticate()
        capacity_guard_rejections(durable_rejects=True)

        assert request_delete_durable_queue(client, "bad:id").status_code == 503

    def test_a_rejected_token_is_not_reported_as_a_bad_queue_id(
        self, client, override_authenticate
    ):
        # Same ordering, one dependency later: an unauthenticated caller is
        # told it is unauthenticated rather than being told how the service
        # validates fields it was never entitled to send.
        override_authenticate(side_effect=AuthenticationError("Token expired"))

        assert request_delete_durable_queue(client, "bad:id").status_code == 401


# A filter group as the query string carries it: a JSON list, which
# ``_parse_new_filter_groups`` / ``_parse_prev_filter_groups`` validate into
# ``FilterGroup`` objects before the route body runs. Two DIFFERENT groups,
# so a test can tell the before-list from the after-list in the call the
# route makes.
PREVIOUS_FILTER_GROUPS_JSON = json.dumps(
    [
        {
            "event_type": "test_event",
            "filters": [{"filter_type": "eq", "resource_id": "before"}],
        }
    ]
)
NEW_FILTER_GROUPS_JSON = json.dumps(
    [
        {
            "event_type": "test_event",
            "filters": [{"filter_type": "eq", "resource_id": "after"}],
        }
    ]
)

RECONNECT_TOKEN = "a-reconnect-token"


def _resource_ids(filter_groups):
    """The resource ids of a parsed filter-group list, or None."""
    if filter_groups is None:
        return None
    return [f.resource_id for group in filter_groups for f in group.filters]


class TestLastEventIdFilterUpdate:
    """
    What the ``Last-Event-ID`` header does with filters on the way in.

    A browser's automatic SSE reconnect replays the request URL it opened
    the stream with, so a stream opened as a fresh connect replays its
    ``filter_groups`` with no ``previous_filter_groups`` -- and passing
    those on would fail as an incomplete filter update. Sending
    ``previous_filter_groups`` is what makes a request an update, so a
    client that sends one asked for an update deliberately and gets one,
    whichever carrier brought the token.

    Read through the ``non_durable_events_stream`` stub because the
    decision is made in the route body, between parameter parsing and the
    handler: what the handler is CALLED WITH is the whole contract.
    """

    @pytest.fixture(autouse=True)
    def authenticated(self, override_authenticate):
        override_authenticate()

    @pytest.fixture
    def handler(self, stub_gated_route_bodies):
        return stub_gated_route_bodies["non_durable_events_stream"]

    @pytest.fixture
    def call_args(self, client, handler):
        """
        Issue a request and hand back ``(filter_groups,
        previous_filter_groups)`` as the route passed them on.
        """

        def _request(*, header=False, query=False, new=False, previous=False):
            params = {}
            headers = dict(AUTH_HEADER)
            if header:
                headers["Last-Event-ID"] = RECONNECT_TOKEN
            if query:
                params["reconnect_token"] = RECONNECT_TOKEN
            if new:
                params["filter_groups"] = NEW_FILTER_GROUPS_JSON
            if previous:
                params["previous_filter_groups"] = PREVIOUS_FILTER_GROUPS_JSON

            response = client.get(
                NON_DURABLE_STREAM_PATH, params=params, headers=headers
            )
            assert response.status_code == 200, response.text

            _request_arg, filter_groups, previous_filter_groups, _token = (
                handler.call_args.args
            )
            return _resource_ids(filter_groups), _resource_ids(previous_filter_groups)

        return _request

    def test_header_with_both_lists_forwards_the_new_filters(self, call_args):
        # The update the header could not express before: both lists are
        # present, so this is a deliberate filter update.
        new, _previous = call_args(header=True, new=True, previous=True)

        assert new == ["after"]

    def test_header_with_both_lists_forwards_the_previous_filters(self, call_args):
        _new, previous = call_args(header=True, new=True, previous=True)

        assert previous == ["before"]

    def test_header_with_only_new_filters_drops_them(self, call_args):
        # The browser replay: the URL a fresh connect was opened with
        # carries its filter_groups and no previous_filter_groups. Passing
        # them on would fail as an incomplete update, so the stream resumes
        # as it was.
        new, _previous = call_args(header=True, new=True)

        assert new is None

    def test_header_alone_forwards_no_filters(self, call_args):
        assert call_args(header=True) == (None, None)

    def test_header_with_only_previous_filters_forwards_them_uncleared(self, call_args):
        # The half-update: a previous list with nothing to update TO. The
        # route does not clear it -- sending one is what makes a request an
        # update, so the shape reaches the handler and `get_instance`
        # rejects it as an incomplete update, exactly as it does when the
        # query carrier brings the same shape. Only the forwarding is this
        # route's contract; the 400 is pinned in the consumer's tests.
        assert call_args(header=True, previous=True) == (None, ["before"])

    def test_the_query_carrier_with_both_lists_is_unchanged(self, call_args):
        # The deprecated carrier's filter-update path is untouched.
        assert call_args(query=True, new=True, previous=True) == (
            ["after"],
            ["before"],
        )

    def test_the_query_carrier_keeps_filters_without_a_previous_list(self, call_args):
        # No clearing on the query path, ever: only a browser replays a URL,
        # and only the header carries a browser's token.
        new, _previous = call_args(query=True, new=True)

        assert new == ["after"]

    def test_filters_alone_are_forwarded_on_a_fresh_connect(self, call_args):
        # The control: with no token at all this is a fresh connect, and its
        # filters must survive whatever the reconnect branch does.
        new, _previous = call_args(new=True)

        assert new == ["after"]


# The two carriers of the reconnect token, paired with the ``detail[0].loc``
# a client reads to find out which one it got wrong.
RECONNECT_TOKEN_CARRIERS = {
    "query": (request_non_durable_stream_with_token, ["query", "reconnect_token"]),
    "last-event-id-header": (
        request_non_durable_stream_with_last_event_id,
        ["header", "last-event-id"],
    ),
}


class TestReconnectTokenConstrainedOnTheNonDurableStream:
    """
    A reconnect token becomes the non-durable queue's broker name, so both
    its length and its alphabet are constrained.

    It arrives two ways -- the ``reconnect_token`` query parameter a
    manually reconnecting client sends, and the ``Last-Event-ID`` header a
    browser sends on its own SSE reconnect -- and both must carry the same
    constraint. An unconstrained header would be an unvalidated way in to
    the same broker queue name.

    The REST half of the enforcement is declarative (``pattern=`` on the
    parameter), matching the imperative ``validate_reconnect_token`` the
    gRPC surface runs, so both surfaces reject the same tokens for the same
    reason.
    """

    @pytest.mark.parametrize(
        "make_request",
        [entry[0] for entry in RECONNECT_TOKEN_CARRIERS.values()],
        ids=list(RECONNECT_TOKEN_CARRIERS),
    )
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    def test_a_malformed_token_returns_422(
        self, client, make_request, token, override_authenticate
    ):
        override_authenticate()

        response = make_request(client, token)

        assert response.status_code == 422

    @pytest.mark.parametrize(
        "make_request, expected_loc",
        RECONNECT_TOKEN_CARRIERS.values(),
        ids=list(RECONNECT_TOKEN_CARRIERS),
    )
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    def test_the_422_body_names_the_parameter_that_carried_the_token(
        self, client, make_request, expected_loc, token, override_authenticate
    ):
        # A client that sends the token both ways has to be told which one
        # the service objected to.
        override_authenticate()

        response = make_request(client, token)

        assert response.json()["detail"][0]["loc"] == expected_loc

    @pytest.mark.parametrize(
        "make_request",
        [entry[0] for entry in RECONNECT_TOKEN_CARRIERS.values()],
        ids=list(RECONNECT_TOKEN_CARRIERS),
    )
    def test_a_maximum_length_token_reaches_the_handler(
        self, client, make_request, override_authenticate, stub_gated_route_bodies
    ):
        override_authenticate()

        response = make_request(client, MAX_LENGTH_RECONNECT_TOKEN)

        assert response.status_code == 200

    @pytest.mark.parametrize(
        "make_request",
        [entry[0] for entry in RECONNECT_TOKEN_CARRIERS.values()],
        ids=list(RECONNECT_TOKEN_CARRIERS),
    )
    def test_an_unrecognised_token_of_legal_shape_reaches_the_handler(
        self, client, make_request, override_authenticate, stub_gated_route_bodies
    ):
        # The alphabet is deliberately wide: a token this service did not
        # mint but could have has to reach the lookup and fail there as
        # "queue not found", not be turned away here as malformed.
        override_authenticate()

        response = make_request(client, "not-a-token-we-minted:~!")

        assert response.status_code == 200
