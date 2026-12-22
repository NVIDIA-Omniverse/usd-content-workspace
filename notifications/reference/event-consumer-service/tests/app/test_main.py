# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from notification_common.errors.errors import ServerError
from pydantic import SecretStr
from notification_common.servers import start_servers

from app import main
from app.config import settings as settings_module
from app.grpc.grpc_server import GrpcServer
from app.lib.rabbitmq import management_api, rabbitmq_connector


@pytest.mark.asyncio
class TestRun:
    @pytest.mark.parametrize("uses_rest", [True, False])
    async def test_calls_start_servers(self, uses_rest, mocker):
        # Import RestServer locally to match the import context in main.py
        from app.rest.rest_server import RestServer

        mocker.patch.object(settings_module.settings, "rest_api_enabled", uses_rest)

        spy = mocker.patch.object(start_servers, "start_servers")
        await main.run()

        rest_server_arg = RestServer if uses_rest else None

        spy_args = spy.call_args[0]

        assert spy_args[0] == rabbitmq_connector
        assert spy_args[1] == GrpcServer

        if rest_server_arg is None:
            assert spy_args[2] is None
        else:
            # Checking name because occasionally the class reference comparison
            # would fail due to import context differences
            assert (
                spy_args[2] == rest_server_arg
                or spy_args[2].__name__ == rest_server_arg.__name__
            )


@pytest.mark.asyncio
class TestRunScaler:
    async def test_calls_run_autoscaler(self, mocker):
        from notification_common import scaler

        mock_run_autoscaler = mocker.patch.object(scaler, "run_autoscaler")

        await main.run_scaler()

        mock_run_autoscaler.assert_called_once()


@pytest.fixture
def management_check(mocker):
    """
    The startup check on the settings object ``main.run`` will read.

    Patched on the class of the CURRENT settings instance, looked up at test
    time: other tests reload ``app.config.settings``, which builds a new
    ``Settings`` class, so a class imported at module load could be stale.
    """

    def _patch(**kwargs):
        return mocker.patch.object(
            type(settings_module.settings),
            "require_rabbitmq_management_settings",
            autospec=True,
            **kwargs,
        )

    return _patch


@pytest.mark.asyncio
class TestRunChecksTheManagementSettings:
    """
    ``run`` calls the RabbitMQ management API settings check, which refuses
    to start the service without them while the switch is on, before it
    starts anything.
    """

    async def test_checks_the_management_settings(self, management_check, mocker):
        check = management_check()
        mocker.patch.object(start_servers, "start_servers")

        await main.run()

        check.assert_called_once_with(settings_module.settings)

    async def test_a_failed_check_stops_startup(self, management_check, mocker):
        management_check(side_effect=ServerError("missing management settings"))
        mocker.patch.object(start_servers, "start_servers")

        with pytest.raises(ServerError, match="missing management settings"):
            await main.run()

    async def test_a_failed_check_starts_no_server(self, management_check, mocker):
        management_check(side_effect=ServerError("missing management settings"))
        servers = mocker.patch.object(start_servers, "start_servers")

        with pytest.raises(ServerError):
            await main.run()

        servers.assert_not_called()

    async def test_the_scaler_does_not_check_them(self, management_check, mocker):
        # The scaler talks to no broker management API.
        check = management_check()
        from notification_common import scaler

        mocker.patch.object(scaler, "run_autoscaler")

        await main.run_scaler()

        check.assert_not_called()


@pytest.fixture
def no_management_settings(mocker):
    """The live settings with no management API URL or credential at all."""
    live_settings = settings_module.settings
    mocker.patch.object(live_settings, "rabbitmq_management_url", "")
    mocker.patch.object(live_settings, "rabbitmq_management_username", "")
    mocker.patch.object(live_settings, "rabbitmq_management_password", SecretStr(""))


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_management_settings")
class TestRunWithoutManagementSettings:
    """
    The real startup check, unmocked, against a deployment with no management
    API settings: whether ``run`` starts depends on the switch alone.
    """

    async def test_starts_the_servers_with_the_switch_off(self, mocker):
        servers = mocker.patch.object(start_servers, "start_servers")

        await main.run()

        servers.assert_awaited_once()

    async def test_refuses_to_start_with_the_switch_on(self, management_api_on, mocker):
        mocker.patch.object(start_servers, "start_servers")

        with pytest.raises(ServerError, match="RABBITMQ_MANAGEMENT_URL"):
            await main.run()

    async def test_starts_no_server_with_the_switch_on(self, management_api_on, mocker):
        servers = mocker.patch.object(start_servers, "start_servers")

        with pytest.raises(ServerError):
            await main.run()

        servers.assert_not_called()


@pytest.mark.asyncio
class TestRunClosesTheManagementSession:
    """
    ``run`` closes the durable connect-time checks' own management API
    session once the servers have stopped, however they stop. With the
    management API switch off the session was never opened, and the close
    does nothing.
    """

    @pytest.fixture
    def close_session(self, mocker):
        return mocker.patch.object(management_api, "close_session", autospec=True)

    async def test_closes_it_when_the_servers_stop(self, close_session, mocker):
        mocker.patch.object(start_servers, "start_servers")

        await main.run()

        close_session.assert_awaited_once_with()

    async def test_closes_it_after_the_servers_stop(self, close_session, mocker):
        servers = mocker.patch.object(start_servers, "start_servers")
        servers_running_at_close = []
        close_session.side_effect = lambda: servers_running_at_close.append(
            servers.await_count == 0
        )

        await main.run()

        assert servers_running_at_close == [False]

    async def test_closes_it_when_the_servers_raise(self, close_session, mocker):
        mocker.patch.object(
            start_servers, "start_servers", side_effect=RuntimeError("servers died")
        )

        with pytest.raises(RuntimeError, match="servers died"):
            await main.run()

        close_session.assert_awaited_once_with()
