"""Regression coverage for setup routing and recovery from network failures."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import ucapi
from music_assistant_client.exceptions import CannotConnect, InvalidState
from ucapi import RequestUserInput, UserDataResponse
from ucapi_framework import BaseIntegrationDriver, DeviceEvents, DiscoveredDevice
from ucapi_framework.setup import SetupSteps

from const import DeviceConfig
from device import Device
from ma_connection import wait_for_initial_state
from media_player import MusicAssistantMediaPlayer
from sensor import ActivePlayersSensor
from setup import MusicAssistantSetupFlow

CONFIG = DeviceConfig("server_id", "Music Assistant", "http://music-assistant:8095", "token")


def test_discovery_credentials_and_retry_reach_verification():
    """Credentials and a validation retry continue through the real framework router."""

    async def run():
        flow = MusicAssistantSetupFlow(Mock(), driver=Mock())
        discovered = DiscoveredDevice(identifier=CONFIG.identifier, name=CONFIG.name, address=CONFIG.address)
        flow.get_discovered_devices = Mock(return_value=discovered)
        flow._setup_step = SetupSteps.DISCOVER
        credentials = await flow._handle_user_data_response(UserDataResponse({"choice": CONFIG.identifier}))
        assert isinstance(credentials, RequestUserInput)
        assert flow._pending_address == CONFIG.address

        with patch.object(flow, "_verify_and_build_config", new_callable=AsyncMock) as verify:
            # An unsuccessful attempt redisplays authentication, then a token succeeds.
            verify.side_effect = [flow._credentials_form(CONFIG.address), CONFIG]
            flow._finalize_device_setup = AsyncMock(return_value="completed")
            first = await flow._handle_user_data_response(UserDataResponse({"token": "bad"}))
            assert isinstance(first, RequestUserInput)
            result = await flow._handle_user_data_response(UserDataResponse({"token": "good"}))
            assert result == "completed"
            verify.assert_awaited_with(CONFIG.address, "good")
            flow._finalize_device_setup.assert_awaited_once()

    asyncio.run(run())


def test_listener_failure_is_reported_without_waiting_for_initial_state():
    """A network exception wins immediately over an unset readiness event."""

    async def run():
        async def fail():
            raise CannotConnect(OSError("Network is unreachable"))

        listener = asyncio.create_task(fail())
        with pytest.raises(CannotConnect, match="Network is unreachable"):
            await asyncio.wait_for(wait_for_initial_state(listener, asyncio.Event()), timeout=0.5)

    asyncio.run(run())


def test_listener_stopping_without_state_is_a_connection_failure():
    async def run():
        listener = asyncio.create_task(asyncio.sleep(0))
        with pytest.raises(ConnectionError, match="listener stopped"):
            await wait_for_initial_state(listener, asyncio.Event())

    asyncio.run(run())


def test_initial_state_timeout_leaves_listener_for_owner_to_clean_up():
    async def run():
        listener = asyncio.create_task(asyncio.Event().wait())
        try:
            with pytest.raises(TimeoutError, match="initial state"):
                await wait_for_initial_state(listener, asyncio.Event(), timeout=0.001)
            assert not listener.done()
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    asyncio.run(run())


def test_framework_recovers_from_initial_network_failure():
    """The framework retries with a fresh client; the device requires loaded state."""

    async def run():
        device = Device(CONFIG, asyncio.get_running_loop())
        device._reconnect_delay = 0.001
        connected = asyncio.Event()
        device.events.on(DeviceEvents.CONNECTED, lambda _id: connected.set())
        failed = SimpleNamespace(connection=SimpleNamespace(connected=False), subscribe=Mock(), disconnect=AsyncMock())
        failed.start_listening = AsyncMock(side_effect=CannotConnect(OSError("Network is unreachable")))
        healthy = SimpleNamespace(connection=SimpleNamespace(connected=False), subscribe=Mock(), players=[])

        async def listen(init_ready):
            healthy.connection.connected = True
            assert not device.check_client_connected()
            init_ready.set()
            await asyncio.Event().wait()

        async def disconnect():
            healthy.connection.connected = False

        healthy.start_listening = listen
        healthy.disconnect = AsyncMock(side_effect=disconnect)
        device.create_client = AsyncMock(side_effect=[failed, healthy])
        device.push_update = Mock()
        try:
            await device.connect()
            await asyncio.wait_for(connected.wait(), timeout=0.5)
            assert device.is_connected
            assert device.create_client.await_count == 2
            failed.disconnect.assert_awaited_once()
        finally:
            await device.disconnect()
        assert not device.check_client_connected()
        assert device._listen_task is None
        healthy.disconnect.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("success", [True, False])
def test_setup_always_stops_verification_listener(success):
    async def run():
        stopped = asyncio.Event()
        client = SimpleNamespace(server_info=SimpleNamespace(server_id="server-id"), disconnect=AsyncMock())

        async def listen(init_ready):
            try:
                if not success:
                    raise CannotConnect(OSError("Network is unreachable"))
                init_ready.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        client.start_listening = listen
        flow = MusicAssistantSetupFlow(Mock(), driver=Mock())
        with patch("setup.MusicAssistantClient", return_value=client):
            result = await flow._verify_and_build_config(CONFIG.address, "token")
        assert stopped.is_set()
        client.disconnect.assert_awaited_once()
        assert isinstance(result, DeviceConfig if success else RequestUserInput)

    asyncio.run(run())


def test_active_players_sensor_resolves_to_server_config():
    async def run():
        sensor = ActivePlayersSensor(CONFIG, Mock())
        driver = BaseIntegrationDriver(device_class=Device, entity_classes=[])
        assert sensor.id == "sensor.server_id.active_players"
        assert driver.device_from_entity_id(sensor.id) == CONFIG.identifier

    asyncio.run(run())


def test_cancelled_setup_closes_pending_connection():
    async def run():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def listen(init_ready):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        client = SimpleNamespace(start_listening=listen, disconnect=AsyncMock())
        flow = MusicAssistantSetupFlow(Mock(), driver=Mock())
        with patch("setup.MusicAssistantClient", return_value=client):
            task = asyncio.create_task(flow._verify_and_build_config(CONFIG.address, "token"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert stopped.is_set()
        client.disconnect.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("method", ["browse", "search"])
@pytest.mark.parametrize("disconnect_during_request", [False, True])
def test_media_requests_during_recovery_return_service_unavailable(method, disconnect_during_request):
    async def run():
        device = Mock()
        device.is_connected = disconnect_during_request
        entity = MusicAssistantMediaPlayer(CONFIG, device, "player", "Kitchen")

        async def request(*_args, **_kwargs):
            device.is_connected = False
            raise InvalidState("Not connected")

        with patch(f"media_player.ma_browser.{method}", new_callable=AsyncMock, side_effect=request) as operation:
            assert await getattr(entity, method)(Mock()) == ucapi.StatusCodes.SERVICE_UNAVAILABLE
            assert operation.await_count == int(disconnect_during_request)

    asyncio.run(run())
