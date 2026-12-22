# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Every RPC validates its queue id, or its reconnect token, before it touches the
broker or writes the value to a log line or a span attribute.
"""

import grpc
import pytest

from app.grpc import non_durable_events_rpc
from app.grpc import event_consumer_servicer as servicer_module
from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import (
    AuthenticationError,
    ChannelNotAvailableError,
    UnprocessableError,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    QUEUE_ID_VALIDATING_RPCS,
    SECRET_RECONNECT_TOKEN,
    SPAN_STAMPING_QUEUE_ID_RPCS,
    VALID_QUEUE_ID,
    drive_consume_non_durable_events,
    install_consume_non_durable_events,
)
from tests.fixtures.queue_id_bounds import (
    MALFORMED_QUEUE_IDS,
    MALFORMED_QUEUE_ID_IDS,
    MALFORMED_RECONNECT_TOKENS,
    MALFORMED_RECONNECT_TOKEN_IDS,
    MAX_LENGTH_RECONNECT_TOKEN,
    MAX_QUEUE_ID_LENGTH,
    OVER_LONG_RECONNECT_TOKEN,
)


class TestQueueIdValidatedOnEveryDurableRpc:
    """
    Every gRPC surface taking a client-supplied queue_id applies the same
    check, before it touches the broker.

    The byte-budget arithmetic behind ``QUEUE_ID_PATTERN`` only holds if
    ALL of them do: a single unvalidated surface reintroduces over-long
    broker names, which fail while the AMQP frame is being built rather
    than at the broker -- so none of the queue-facing error paths ever see
    them, and the client gets a bare ``ValueError`` about a limit it never
    chose.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_queue_id_is_rejected(
        self, rpc, queue_id, servicer, mock_context, mocker
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        with pytest.raises(UnprocessableError):
            await drive_rpc(servicer, mock_context, queue_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_queue_id_does_no_broker_work(
        self, rpc, queue_id, servicer, mock_context, mocker
    ):
        # Validation runs before a channel is checked out, so a rejected id
        # costs the durable pool nothing.
        install_downstream, drive_rpc = rpc
        downstream = install_downstream(mocker)

        with pytest.raises(UnprocessableError):
            await drive_rpc(servicer, mock_context, queue_id)

        downstream.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    async def test_a_malformed_queue_id_maps_to_invalid_argument(
        self, rpc, servicer, mock_context, mocker
    ):
        # The status the client actually receives, through the same
        # ``ErrorDetails`` mapping the exception interceptor aborts with.
        # Asserted per surface because a client that switched from create
        # to update must not have to handle a second error class.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        with pytest.raises(UnprocessableError) as exc_info:
            await drive_rpc(servicer, mock_context, "bad:id")

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.INVALID_ARGUMENT
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    async def test_a_well_formed_queue_id_is_accepted(
        self, rpc, servicer, mock_context, mocker
    ):
        # The other half: the check rejects what it should and nothing
        # else, so a legal id still reaches the broker.
        install_downstream, drive_rpc = rpc
        downstream = install_downstream(mocker)

        await drive_rpc(servicer, mock_context, "a" * MAX_QUEUE_ID_LENGTH)

        downstream.assert_called_once()


@pytest.fixture
def patched_validate_reconnect_token(mocker):
    """
    Replace the reconnect-token bound check for one test.

    Patched on ``non_durable_events_rpc`` -- the module that imported the
    name -- so a rename of the import fails at the patch site instead of
    leaving a test that silently asserts nothing.
    """
    return mocker.patch.object(non_durable_events_rpc, "validate_reconnect_token")


class TestConsumeNonDurableEventsReconnectTokenBound:
    """
    A reconnect token becomes the non-durable queue's broker name, so its
    length AND its alphabet are constrained at the boundary.

    The alphabet is deliberately wide -- printable ASCII. The token is
    opaque to the client, which only ever echoes back one the server
    minted, so a token that is merely unrecognized must keep reaching the
    lookup and failing as "queue not found" rather than being rejected here
    as malformed. What is rejected is what a broker queue name cannot carry
    at all, which would otherwise die in pamqp's frame builder as a bare
    ``ValueError`` naming neither the field nor the rule.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    async def test_a_malformed_token_is_rejected(
        self, token, servicer, mock_context, mocker
    ):
        install_consume_non_durable_events(mocker)

        with pytest.raises(UnprocessableError):
            await drive_consume_non_durable_events(servicer, mock_context, token)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    async def test_a_malformed_token_never_reaches_the_consumer(
        self, token, servicer, mock_context, mocker
    ):
        # The point of checking here: a token the broker cannot name a
        # queue with never gets a channel checked out on its behalf.
        get_instance = install_consume_non_durable_events(mocker)

        with pytest.raises(UnprocessableError):
            await drive_consume_non_durable_events(servicer, mock_context, token)

        get_instance.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    async def test_a_malformed_token_maps_to_invalid_argument(
        self, token, servicer, mock_context, mocker
    ):
        install_consume_non_durable_events(mocker)

        with pytest.raises(UnprocessableError) as exc_info:
            await drive_consume_non_durable_events(servicer, mock_context, token)

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.INVALID_ARGUMENT
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "token", MALFORMED_RECONNECT_TOKENS, ids=MALFORMED_RECONNECT_TOKEN_IDS
    )
    async def test_the_rejection_does_not_echo_the_token(
        self, token, servicer, mock_context, mocker
    ):
        # The message travels: the rejection's text is rendered in
        # ``ExceptionInterceptor``'s ERROR line and on the call's span before
        # it is returned, so a token echoed here reaches the log aggregator
        # on both sides of the call.
        install_consume_non_durable_events(mocker)

        with pytest.raises(UnprocessableError) as exc_info:
            await drive_consume_non_durable_events(servicer, mock_context, token)

        assert token not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_maximum_length_token_still_opens_the_stream(
        self, servicer, mock_context, mocker
    ):
        get_instance = install_consume_non_durable_events(mocker)

        await drive_consume_non_durable_events(
            servicer, mock_context, MAX_LENGTH_RECONNECT_TOKEN
        )

        get_instance.assert_called_once()

    @pytest.mark.asyncio
    async def test_an_unrecognised_token_of_legal_shape_still_reaches_the_lookup(
        self, servicer, mock_context, mocker
    ):
        # The whole reason the alphabet is printable ASCII rather than the
        # durable id's much narrower set: a token this service did not mint
        # but could have has to fail as NOT_FOUND from the lookup, not as a
        # 422 from this gate.
        get_instance = install_consume_non_durable_events(mocker)

        await drive_consume_non_durable_events(
            servicer, mock_context, "not-a-token-we-minted:~!"
        )

        get_instance.assert_called_once()


class TestConsumeNonDurableEventsFreshStreamSendsNoToken:
    """
    An absent token is not a malformed one.

    proto3 has no absent string: a first request carrying no
    ``reconnect_token`` at all -- the ordinary fresh-stream case, which is
    most of this RPC's traffic -- arrives as ``""``. The pattern requires
    at least one character, so validating unconditionally would 422 every
    new stream. The servicer therefore asks whether there IS a token before
    asking whether it is a valid one.

    The REST halves need no such guard: an omitted query parameter or
    header is ``None`` there, and an explicitly empty one is a supplied
    value that names no queue.
    """

    @pytest.mark.asyncio
    async def test_a_fresh_stream_does_not_validate_a_token(
        self, servicer, mock_context, mocker, patched_validate_reconnect_token
    ):
        install_consume_non_durable_events(mocker)

        await drive_consume_non_durable_events(servicer, mock_context)

        patched_validate_reconnect_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_fresh_stream_opens(self, servicer, mock_context, mocker):
        # The consequence, with the real validator in place: dropping the
        # emptiness guard turns every new stream into an INVALID_ARGUMENT.
        get_instance = install_consume_non_durable_events(mocker)

        await drive_consume_non_durable_events(servicer, mock_context)

        get_instance.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_reconnecting_stream_does_validate_its_token(
        self, servicer, mock_context, mocker, patched_validate_reconnect_token
    ):
        # The other half of the guard: skipping validation whenever the
        # field is falsy must not have skipped it for a real token.
        install_consume_non_durable_events(mocker)

        await drive_consume_non_durable_events(
            servicer, mock_context, SECRET_RECONNECT_TOKEN
        )

        patched_validate_reconnect_token.assert_called_once_with(SECRET_RECONNECT_TOKEN)

    @pytest.mark.asyncio
    async def test_a_refused_stream_never_validates_the_token(
        self,
        servicer,
        mock_context,
        capacity_guard_rejections,
        patched_authenticate,
        patched_validate_reconnect_token,
    ):
        # Admission stays ahead of everything, so a shed stream is refused
        # with the RESOURCE_EXHAUSTED the proxy retries on -- not with a
        # 422 about a token the pod never had capacity to serve anyway.
        patched_authenticate()
        capacity_guard_rejections(non_durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError):
            await drive_consume_non_durable_events(
                servicer, mock_context, OVER_LONG_RECONNECT_TOKEN
            )

        patched_validate_reconnect_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_not_followed_by_field_validation(
        self,
        servicer,
        mock_context,
        patched_authenticate,
        patched_validate_reconnect_token,
    ):
        # An unauthenticated caller is told it is unauthenticated. Reporting
        # a malformed field first would tell a caller with no valid token
        # something about how the service validates its inputs.
        patched_authenticate(side_effect=AuthenticationError("Token expired"))

        with pytest.raises(AuthenticationError):
            await drive_consume_non_durable_events(
                servicer, mock_context, OVER_LONG_RECONNECT_TOKEN
            )

        patched_validate_reconnect_token.assert_not_called()


@pytest.fixture
def patched_logger_info(mocker):
    """Capture the servicer's own INFO lines, for one test."""
    return mocker.patch.object(servicer_module.logger, "info")


class TestDurableRpcsValidateBeforeTheyObserve:
    """
    A rejected queue_id never reaches a log line or a span attribute.

    The id is client-controlled and unbounded until the check runs, so
    observing it first lets one rejected request write an arbitrarily large
    log line -- and lets the caller choose the text that appears in it. The
    assertions are made uniformly across every queue_id-taking RPC, so an
    attribute or a log line added ahead of validation on any one of them
    fails here rather than shipping.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_queue_id_is_never_logged(
        self, rpc, queue_id, servicer, mock_context, mocker, patched_logger_info
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        with pytest.raises(UnprocessableError):
            await drive_rpc(servicer, mock_context, queue_id)

        patched_logger_info.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_queue_id_never_reaches_a_span_attribute(
        self, rpc, queue_id, servicer, mock_context, mocker, patched_span_attributes
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        with pytest.raises(UnprocessableError):
            await drive_rpc(servicer, mock_context, queue_id)

        patched_span_attributes.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", SPAN_STAMPING_QUEUE_ID_RPCS)
    async def test_a_well_formed_queue_id_reaches_a_span_attribute(
        self, rpc, servicer, mock_context, mocker, patched_span_attributes
    ):
        # The positive control for the guard above. Only these two RPCs stamp
        # the id on the span, so without this the "never" assertion would
        # still hold with the stamping -- or the validation -- deleted.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        await drive_rpc(servicer, mock_context, VALID_QUEUE_ID)

        patched_span_attributes.assert_called_once_with(queue_id=VALID_QUEUE_ID)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    async def test_a_well_formed_queue_id_is_logged(
        self, rpc, servicer, mock_context, mocker, patched_logger_info
    ):
        # The other half: moving validation earlier must not have dropped
        # the line an operator reads these RPCs' traffic from.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)

        await drive_rpc(servicer, mock_context, VALID_QUEUE_ID)

        patched_logger_info.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_admission_still_precedes_validation(
        self,
        rpc,
        queue_id,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
    ):
        # A shed stream must be refused with the RESOURCE_EXHAUSTED the
        # proxy retries on, not with a 422 about a field the pod never had
        # capacity to serve.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        capacity_guard_rejections(durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError):
            await drive_rpc(servicer, mock_context, queue_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", QUEUE_ID_VALIDATING_RPCS)
    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_authentication_still_precedes_validation(
        self,
        rpc,
        queue_id,
        servicer,
        mock_context,
        mocker,
        patched_authenticate,
    ):
        # An unauthenticated caller is told it is unauthenticated, rather
        # than being told how the service validates its inputs.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        patched_authenticate(side_effect=AuthenticationError("Token expired"))

        with pytest.raises(AuthenticationError):
            await drive_rpc(servicer, mock_context, queue_id)
