# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import signal
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from notification_common.rest import notification_rest_server
from notification_common.rest.notification_rest_server import NotificationRestServer

# Upper bound for the real server's start and stop handshake. Uvicorn's main
# loop polls should_exit every 0.1s, so a couple of seconds is ample slack.
SERVER_LIFECYCLE_TIMEOUT_SECONDS = 5


@pytest.fixture
def noop_signal_handler():
    """
    Install a do-nothing process handler for a signal and restore the original.

    A delivered signal has to land on something harmless: the default SIGTERM
    disposition kills the test process and the default SIGINT disposition
    raises KeyboardInterrupt. Whatever was installed before is always put back,
    so that a test can deliver a real signal without leaving the pytest
    process's own handlers altered.
    """
    originals = {}

    def _install(handled_signal):
        originals[handled_signal] = signal.getsignal(handled_signal)
        signal.signal(handled_signal, lambda *_args: None)

    yield _install

    for handled_signal, original in originals.items():
        signal.signal(handled_signal, original)


class TestRequireUvicornCaptureSignals:
    """The import-time guard for the capture_signals override."""

    def test_passes_for_the_installed_uvicorn(self):
        notification_rest_server._require_uvicorn_capture_signals()

    def test_raises_import_error_when_the_seam_is_missing(self):
        class ServerWithoutTheSeam:
            pass

        with pytest.raises(ImportError, match="capture_signals"):
            notification_rest_server._require_uvicorn_capture_signals(
                ServerWithoutTheSeam
            )

    def test_inherited_seam_does_not_count(self):
        """A subclass that merely inherits the method is not the class uvicorn
        ships; the guard must look at the class's own namespace."""

        class Inheriting(notification_rest_server.uvicorn.Server):
            pass

        with pytest.raises(ImportError, match="capture_signals"):
            notification_rest_server._require_uvicorn_capture_signals(Inheriting)


class TestDefaultLifespan:
    """Tests for _default_lifespan method."""

    @pytest.mark.asyncio
    async def test_default_lifespan_logs_startup(
        self, mocker, lifespan_function, mock_lifespan_app
    ):
        """Test that default lifespan logs startup message."""
        spy = mocker.patch.object(notification_rest_server, "logger")
        mocker.patch.object(asyncio, "sleep", new_callable=AsyncMock)

        async with lifespan_function(mock_lifespan_app):
            pass

        spy.info.assert_any_call("REST server starting up...")

    @pytest.mark.asyncio
    async def test_default_lifespan_logs_shutdown(
        self, mocker, lifespan_function, mock_lifespan_app
    ):
        """Test that default lifespan logs shutdown messages."""
        spy = mocker.patch.object(notification_rest_server, "logger")
        mocker.patch.object(asyncio, "sleep", new_callable=AsyncMock)

        async with lifespan_function(mock_lifespan_app):
            pass

        spy.info.assert_any_call("REST server shutting down with 5 second grace...")
        spy.info.assert_any_call("REST server shutdown complete")

    @pytest.mark.asyncio
    async def test_default_lifespan_sleeps_five_seconds(
        self, mocker, lifespan_function, mock_lifespan_app
    ):
        """Test that default lifespan sleeps for 5 seconds on shutdown."""
        mocker.patch.object(notification_rest_server, "logger")
        spy = mocker.patch.object(asyncio, "sleep", new_callable=AsyncMock)

        async with lifespan_function(mock_lifespan_app):
            pass

        spy.assert_called_once_with(5)


class TestStartServer:
    """Tests for start_server method."""

    @pytest.mark.asyncio
    async def test_raises_error_if_app_not_created(self, shutdown_event):
        """Test that start_server raises error if create_app not called."""
        # Clear the instance
        NotificationRestServer._app_instance = None

        with pytest.raises(RuntimeError, match="App instance not created"):
            await NotificationRestServer.start_server(shutdown_event)

    @pytest.mark.asyncio
    async def test_creates_uvicorn_config(
        self,
        basic_app,
        mock_common_settings,
        mock_uvicorn_components,
        immediate_shutdown_event,
    ):
        """Test that start_server creates uvicorn config correctly."""
        await NotificationRestServer.start_server(immediate_shutdown_event)

        config_spy = mock_uvicorn_components["config_spy"]
        config_spy.assert_called_once()
        call_kwargs = config_spy.call_args[1]
        assert call_kwargs["app"] == basic_app
        assert call_kwargs["host"] == "0.0.0.0"
        assert call_kwargs["port"] == 8001
        assert call_kwargs["log_level"] == "info"
        assert call_kwargs["log_config"] is None
        assert call_kwargs["loop"] == "asyncio"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "access_logs_on, uvicorn_access_log",
        [(False, True), (True, False)],
        ids=["access-logs-off", "access-logs-on"],
    )
    async def test_uvicorn_access_log_is_on_only_while_access_logs_are_off(
        self,
        basic_app,
        mock_common_settings,
        mock_uvicorn_components,
        immediate_shutdown_event,
        mocker,
        access_logs_on,
        uvicorn_access_log,
    ):
        # start_server imports the settings when it runs, so the object to patch
        # is the one mock_common_settings resolved, not a test module's own
        # import of it.
        mocker.patch.object(mock_common_settings, "access_log_enabled", access_logs_on)

        await NotificationRestServer.start_server(immediate_shutdown_event)

        config_kwargs = mock_uvicorn_components["config_spy"].call_args.kwargs
        assert config_kwargs["access_log"] is uvicorn_access_log

    @pytest.mark.asyncio
    async def test_starts_uvicorn_server(
        self,
        basic_app,
        mock_common_settings,
        mock_uvicorn_components,
        immediate_shutdown_event,
    ):
        """Test that start_server starts uvicorn server with the built config."""
        await NotificationRestServer.start_server(immediate_shutdown_event)

        config_spy = mock_uvicorn_components["config_spy"]
        server_spy = mock_uvicorn_components["server_spy"]
        mock_server = mock_uvicorn_components["mock_server"]
        server_spy.assert_called_once_with(config_spy.return_value)
        mock_server.serve.assert_called_once()

    @pytest.mark.asyncio
    async def test_waits_for_shutdown_event(
        self, basic_app, mock_common_settings, mock_uvicorn_components, mocker
    ):
        """Test that start_server waits for shutdown event."""
        shutdown_event = asyncio.Event()
        wait_spy = mocker.spy(shutdown_event, "wait")
        shutdown_event.set()  # Immediately trigger shutdown

        await NotificationRestServer.start_server(shutdown_event)

        wait_spy.assert_called_once()

    @pytest.mark.asyncio
    async def test_sets_should_exit_on_shutdown(
        self,
        basic_app,
        mock_common_settings,
        mock_uvicorn_components,
        immediate_shutdown_event,
    ):
        """Test that start_server sets should_exit on shutdown."""
        await NotificationRestServer.start_server(immediate_shutdown_event)

        mock_server = mock_uvicorn_components["mock_server"]
        assert mock_server.should_exit is True

    @staticmethod
    @asynccontextmanager
    async def _serving(shutdown_event, handle):
        """
        Run the REST server for the duration of the block.

        The block is entered once the server is actually up, so that it can
        observe the process while the server serves. Leaving the block always
        shuts the server down again, even if the block raised, so that a failed
        assertion cannot strand a running server.
        """
        task = asyncio.create_task(NotificationRestServer.start_server(shutdown_event))
        try:
            await asyncio.wait_for(
                handle.started.wait(), timeout=SERVER_LIFECYCLE_TIMEOUT_SECONDS
            )
            yield
        finally:
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=SERVER_LIFECYCLE_TIMEOUT_SECONDS)

    @pytest.mark.asyncio
    async def test_stops_only_once_shutdown_event_is_set(
        self,
        basic_app,
        mock_common_settings,
        mock_uvicorn_components,
        shutdown_event,
    ):
        """
        Test that start_server has not set should_exit when it awaits serve().

        Nothing has asked the server to stop at that point: the shutdown event
        is still clear, and the drain sequence in start_servers is what sets it
        at the end of the drain. The state is sampled at the moment serve() is
        awaited rather than after a wall-clock window, so that the test cannot
        pass merely by outrunning a regression. No signal is delivered here --
        the SIGTERM contract is covered by
        test_keeps_serving_when_the_signal_is_delivered -- and the matching
        "stopped after the event" half lives in
        test_sets_should_exit_on_shutdown.
        """
        mock_server = mock_uvicorn_components["mock_server"]
        serving = asyncio.Event()
        observed = {}

        async def _sample_should_exit():
            observed["at_serve"] = mock_server.should_exit
            serving.set()

        mock_server.serve = AsyncMock(side_effect=_sample_should_exit)

        task = asyncio.create_task(NotificationRestServer.start_server(shutdown_event))
        try:
            await asyncio.wait_for(
                serving.wait(), timeout=SERVER_LIFECYCLE_TIMEOUT_SECONDS
            )
        finally:
            # Always release the task, so that a failure above cannot strand it.
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=SERVER_LIFECYCLE_TIMEOUT_SECONDS)

        assert observed["at_serve"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handled_signal",
        [signal.SIGINT, signal.SIGTERM],
        ids=["sigint", "sigterm"],
    )
    async def test_leaves_process_signal_handler_untouched(
        self,
        handled_signal,
        basic_app,
        mock_common_settings,
        unbound_rest_server,
        shutdown_event,
    ):
        """
        Test that a running REST server does not replace the process's signal
        handlers.

        Stock uvicorn installs its own handle_exit for SIGINT/SIGTERM while it
        serves, which would race the shutdown sequence that start_servers owns.
        The handler is therefore read while the server is actually up, since
        uvicorn's capture_signals restores the original one on the way out.
        """
        handler_before = signal.getsignal(handled_signal)

        async with self._serving(shutdown_event, unbound_rest_server):
            handler_while_serving = signal.getsignal(handled_signal)

        assert handler_while_serving is handler_before

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "delivered_signal",
        [signal.SIGINT, signal.SIGTERM],
        ids=["sigint", "sigterm"],
    )
    async def test_keeps_serving_when_the_signal_is_delivered(
        self,
        delivered_signal,
        basic_app,
        mock_common_settings,
        unbound_rest_server,
        shutdown_event,
        noop_signal_handler,
    ):
        """
        Test that a signal delivered to the process does not stop the server.

        This is the issue's contract exercised end to end, against a real
        signal rather than a spy: stock uvicorn's capture_signals binds
        handle_exit to SIGINT/SIGTERM while it serves, which flips should_exit
        the instant the signal lands and closes the listening socket while
        start_servers is only just beginning to drain.
        """
        noop_signal_handler(delivered_signal)

        async with self._serving(shutdown_event, unbound_rest_server):
            signal.raise_signal(delivered_signal)
            stopped = unbound_rest_server.server.should_exit

        assert stopped is False

    @pytest.mark.asyncio
    async def test_serves_the_default_server_header(
        self,
        basic_app,
        mock_common_settings,
        unbound_rest_server,
        shutdown_event,
    ):
        """
        Test that the running server still populates its default headers.

        Uvicorn's own serving loop is what refreshes the Date and Server
        headers, so this pins that overriding capture_signals left the
        inherited loop -- and the response headers it maintains -- in place.
        """
        async with self._serving(shutdown_event, unbound_rest_server):
            pass

        headers = dict(unbound_rest_server.server.server_state.default_headers)
        assert b"server" in headers
