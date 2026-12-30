"""Exercise large setup inventories against ucapi's real bounded event queue."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
import ucapi
from ucapi import sensor
from ucapi.api import _WsContext
from ucapi_framework import BaseConfigManager

from const import DeviceConfig
from device import Device
from driver import MusicAssistantIntegrationDriver
from setup import MusicAssistantSetupFlow

CONFIG = DeviceConfig("server", "Music Assistant", "http://music-assistant:8095", "test-token")


def inventory(_config, _device):
    return [sensor.Sensor(f"sensor.server.item_{index}", f"Item {index}", [], {}) for index in range(150)]


def connect_remote(api):
    """Model a writer that is busy until setup finishes, without a real socket."""
    remote = Mock(remote_address=("127.0.0.1", 39206))
    ctx = _WsContext(
        incoming=asyncio.Queue(),
        outgoing=asyncio.Queue(maxsize=100),
        pending={},
        supported_entity_types={ucapi.EntityTypes.SENSOR, ucapi.EntityTypes.WEBVIEW},
    )
    api._clients.add(remote)
    api._ws_contexts[remote] = ctx
    return remote, ctx


def drain(ctx):
    messages = []
    while not ctx.outgoing.empty():
        messages.append(json.loads(ctx.outgoing.get_nowait()))
    return messages


@pytest.mark.parametrize("update_existing", [False, True])
def test_large_setup_delivers_completion_and_full_inventory(tmp_path, caplog, update_existing):
    async def run():
        driver = MusicAssistantIntegrationDriver(
            device_class=Device, entity_classes=[inventory], require_connection_before_registry=True
        )
        driver._connect_device = AsyncMock(return_value=True)
        driver.config_manager = BaseConfigManager(
            str(tmp_path), driver.on_device_added, driver.on_device_removed, config_class=DeviceConfig
        )
        api = driver.api
        try:
            if update_existing:
                driver.config_manager.add_or_update(CONFIG)
                await driver._pending_setup_task
                driver._pending_setup_task = None

            remote, ctx = connect_remote(api)
            flow = MusicAssistantSetupFlow(driver.config_manager, driver=driver)
            if update_existing:
                flow._selected_config_id = CONFIG.identifier

            async def finish_setup(_message):
                # Exercise real save/remove callbacks, background registration,
                # and the framework's wait for inventory completion.
                return await flow._finalize_device_setup(CONFIG, {})

            api._setup_handler = driver.wrap_setup_handler(finish_setup)
            assert await api._set_driver_user_data(remote, 1, {"input_values": {"token": "test-token"}})
            await asyncio.sleep(0)  # Flush any lifecycle event emitter tasks.
            messages = drain(ctx)
            completion = [message for message in messages if message["msg"] == "driver_setup_change"]
            assert completion[-1]["msg_data"] == {"event_type": "STOP", "state": "OK"}
            assert not any(message["msg"] in ("entity_available", "entity_removed") for message in messages)
            assert "Outgoing queue full" not in caplog.text

            # The Remote's post-setup inventory fetch still gets every entity.
            await api._get_available_entities(remote, 2)
            response = drain(ctx)[0]
            entities = response["msg_data"]["available_entities"]
            assert len(entities) == len({entity["entity_id"] for entity in entities}) == 150

            # Normal runtime discovery and removal must still notify the Remote.
            driver.add_entity(sensor.Sensor("sensor.server.extra", "Extra", [], {}))
            await asyncio.sleep(0)
            assert drain(ctx)[0]["msg"] == "entity_available"
            driver.remove_entity("sensor.server.extra")
            await asyncio.sleep(0)
            assert drain(ctx)[0]["msg"] == "entity_removed"
        finally:
            api._clients.clear()
            api._ws_contexts.clear()
            await driver.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("error", [RuntimeError("setup failed"), asyncio.CancelledError()])
def test_setup_scope_resets_after_failure_or_cancellation(error):
    async def run():
        driver = MusicAssistantIntegrationDriver(device_class=Device, entity_classes=[])
        api = driver.api
        try:
            _, ctx = connect_remote(api)

            async def fail(_message):
                driver.add_entity(sensor.Sensor("sensor.server.setup", "Setup", [], {}))
                raise error

            with pytest.raises(type(error)):
                await driver.wrap_setup_handler(fail)(ucapi.UserDataResponse({}))
            driver.add_entity(sensor.Sensor("sensor.server.runtime", "Runtime", [], {}))
            await asyncio.sleep(0)
            messages = drain(ctx)
            assert [message["msg_data"]["entity_id"] for message in messages] == ["sensor.server.runtime"]
        finally:
            api._clients.clear()
            api._ws_contexts.clear()
            await driver.shutdown()

    asyncio.run(run())


def test_concurrent_runtime_discovery_is_not_silenced_by_setup():
    async def run():
        driver = MusicAssistantIntegrationDriver(device_class=Device, entity_classes=[])
        api = driver.api
        started, finish = asyncio.Event(), asyncio.Event()

        async def setup_handler(_message):
            started.set()
            await finish.wait()
            return ucapi.SetupComplete()

        task = None
        try:
            _, ctx = connect_remote(api)
            task = asyncio.create_task(driver.wrap_setup_handler(setup_handler)(ucapi.UserDataResponse({})))
            await started.wait()
            driver.add_entity(sensor.Sensor("sensor.server.runtime", "Runtime", [], {}))
            await asyncio.sleep(0)
            assert drain(ctx)[0]["msg"] == "entity_available"
        finally:
            finish.set()
            if task is not None:
                await task
            api._clients.clear()
            api._ws_contexts.clear()
            await driver.shutdown()

    asyncio.run(run())


def test_background_task_created_in_setup_can_notify_after_setup_finishes():
    async def run():
        driver = MusicAssistantIntegrationDriver(device_class=Device, entity_classes=[])
        api = driver.api
        finish = asyncio.Event()
        background = None

        async def discover_later():
            await finish.wait()
            # Models runtime discovery/reconnect work from a watchdog that was
            # originally created while the device was being set up.
            driver.register_available_entities(CONFIG, Mock())

        async def setup_handler(_message):
            nonlocal background
            background = asyncio.create_task(discover_later())
            return ucapi.SetupComplete()

        try:
            _, ctx = connect_remote(api)
            driver.create_entities = Mock(return_value=[sensor.Sensor("sensor.server.later", "Later", [], {})])
            await driver.wrap_setup_handler(setup_handler)(ucapi.UserDataResponse({}))
            finish.set()
            await background
            await asyncio.sleep(0)
            assert drain(ctx)[0]["msg_data"]["entity_id"] == "sensor.server.later"
        finally:
            finish.set()
            if background is not None:
                await background
            api._clients.clear()
            api._ws_contexts.clear()
            await driver.shutdown()

    asyncio.run(run())
