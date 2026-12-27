"""Minimal reproducers for lifecycle gaps in the installed framework.

Expected failures deliberately assert the missing guarantees. Strict XPASS makes
a future framework fix visible so these cases can become ordinary regressions.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ucapi_framework import BaseIntegrationDriver, DeviceEvents

from const import DeviceConfig
from device import Device
from sensor import ActivePlayersSensor

CONFIG = DeviceConfig("server", "Music Assistant", "http://music-assistant:8095", "token")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ucapi-framework 1.14.0 hub subscription retries disconnect and cancel watchdog recovery",
)
def test_failed_hub_subscription_retains_background_recovery():
    async def run():
        driver = BaseIntegrationDriver(
            device_class=Device, entity_classes=[ActivePlayersSensor], require_connection_before_registry=True
        )
        driver.config_manager = Mock(get=Mock(return_value=CONFIG))
        clients = []

        def factory(_address, session, *, token):
            client = Mock()
            client.start_listening = AsyncMock(side_effect=ConnectionError("network unavailable"))
            client.disconnect = AsyncMock()
            client.connection.connected = False
            clients.append((client, session))
            return client

        try:
            with patch("device.MusicAssistantClient", side_effect=factory):
                await driver.on_subscribe_entities(["sensor.server.active_players"])
            assert len(clients) == 3
            assert all(session.closed for _, session in clients)
            device = driver._device_instances[CONFIG.identifier]
            # Fails: _ensure_device_connected() stopped the last watchdog.
            assert device._watchdog_task is not None and not device._watchdog_task.done()
        finally:
            await driver.shutdown()

    asyncio.run(run())


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ucapi-framework 1.14.0 entity replacement retains old coordinator UPDATE listeners",
)
def test_repeated_entity_registration_releases_replaced_entity_listener():
    async def run():
        driver = BaseIntegrationDriver(device_class=Device, entity_classes=[ActivePlayersSensor])
        try:
            driver.add_configured_device(CONFIG, connect=False)
            device = driver._device_instances[CONFIG.identifier]
            before = len(device.events.listeners(DeviceEvents.UPDATE))
            driver.register_available_entities(CONFIG, device)
            # Fails: the replaced sensor is still subscribed to device updates.
            assert len(device.events.listeners(DeviceEvents.UPDATE)) == before
        finally:
            await driver.shutdown()

    asyncio.run(run())
