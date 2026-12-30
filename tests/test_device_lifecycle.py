"""Exercise integration hooks through the installed framework lifecycle."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from music_assistant_models.enums import PlaybackState
from ucapi import sensor
from ucapi_framework import BaseIntegrationDriver, DeviceEvents

import driver as driver_module
from const import DeviceConfig
from device import Device
from sensor import ActivePlayersSensor

CONFIG = DeviceConfig("server", "Music Assistant", "http://music-assistant:8095", "token")
ENTITY_ID = "sensor.server.active_players"


class PlayerSnapshots(dict):
    """The MA players collection iterates values and also provides get by ID."""

    def __iter__(self):
        return iter(self.values())


class ControlledClient:
    """Control transport readiness, loss, and cleanup without network calls."""

    def __init__(self, _address, session, *, token):
        self.session = session
        self.connection = SimpleNamespace(connected=False)
        self.started = asyncio.Event()
        self.ready = asyncio.Event()
        self.lost = asyncio.Event()
        self.stopped = asyncio.Event()
        self.closing = asyncio.Event()
        self.close_gate = asyncio.Event()
        self.close_gate.set()
        self.fail_start = False
        self.fail_close = False
        self.fail_unsubscribe = False
        self.listen_count = 0
        self.disconnect_count = 0
        self.callbacks = []
        self.players = PlayerSnapshots(
            kitchen=SimpleNamespace(player_id="kitchen", active_source="kitchen", synced_to=None, active_group=None)
        )
        self.player_queues = SimpleNamespace(get=lambda _id: SimpleNamespace(state=PlaybackState.PLAYING))
        self.send_command = AsyncMock()

    def subscribe(self, callback, _events):
        self.callbacks.append(callback)

        def unsubscribe():
            self.callbacks.remove(callback)
            if self.fail_unsubscribe:
                raise RuntimeError("unsubscribe failed")

        return unsubscribe

    async def start_listening(self, init_ready):
        self.listen_count += 1
        self.connection.connected = True
        self.started.set()
        try:
            if self.fail_start:
                raise ConnectionError("startup failed")
            await self.ready.wait()
            init_ready.set()
            await self.lost.wait()
        finally:
            self.connection.connected = False
            self.stopped.set()

    async def disconnect(self):
        self.disconnect_count += 1
        self.closing.set()
        await self.close_gate.wait()
        self.connection.connected = False
        if self.fail_close:
            raise RuntimeError("client close failed")


class DeviceLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """Observe clients, tasks, readiness, events, and resources across transitions."""

    async def asyncSetUp(self):
        self.clients = []
        self.created = asyncio.Queue()
        self.patch = patch("device.MusicAssistantClient", side_effect=self.create_client)
        self.patch.start()
        self.device = Device(CONFIG, asyncio.get_running_loop())
        self.addAsyncCleanup(self.device.shutdown)
        self.addCleanup(self.patch.stop)

    def create_client(self, *args, **kwargs):
        client = ControlledClient(*args, **kwargs)
        self.clients.append(client)
        self.created.put_nowait(client)
        return client

    async def next_client(self):
        client = await asyncio.wait_for(self.created.get(), 1)
        await asyncio.wait_for(client.started.wait(), 1)
        return client

    async def connect_ready(self):
        task = asyncio.create_task(self.device.connect())
        client = await self.next_client()
        client.ready.set()
        self.assertTrue(await task)
        return client

    async def test_concurrent_connect_waits_for_one_complete_initialization(self):
        connected = Mock()
        self.device.events.on(DeviceEvents.CONNECTED, connected)
        first = asyncio.create_task(self.device.connect())
        client = await self.next_client()
        second = asyncio.create_task(self.device.connect())
        await asyncio.sleep(0)  # Let the second caller join the in-flight attempt.
        self.assertFalse(self.device.is_connected)
        self.assertFalse(first.done())
        connected.assert_not_called()
        with self.assertRaises(ConnectionError):
            await self.device.play_pause("kitchen")
        with self.assertRaises(ConnectionError):
            await self.device.play_uri("kitchen", "library://track/1")
        with self.assertRaises(ConnectionError):
            await self.device.add_to_favorites("kitchen")
        client.send_command.assert_not_awaited()
        client.ready.set()
        self.assertEqual(await asyncio.gather(first, second), [True, True])
        self.assertEqual(len(self.clients), 1)
        self.assertEqual(client.listen_count, 1)
        connected.assert_called_once_with(CONFIG.identifier)
        await self.device.play_pause("kitchen")
        client.send_command.assert_awaited_once()

    async def test_disconnect_during_initialization_cancels_startup_and_allows_reconnect(self):
        connected = Mock()
        self.device.events.on(DeviceEvents.CONNECTED, connected)
        task = asyncio.create_task(self.device.connect())
        client = await self.next_client()
        await self.device.disconnect()
        with self.assertRaises(asyncio.CancelledError):
            await task
        connected.assert_not_called()
        self.assertTrue(client.stopped.is_set())
        self.assertTrue(client.session.closed)
        self.assertEqual(client.callbacks, [])
        self.assertFalse(self.device.is_connected)
        replacement = await self.connect_ready()
        self.assertIsNot(client, replacement)
        self.assertTrue(self.device.is_connected)

    async def test_cancelling_connect_propagates_after_resource_cleanup(self):
        task = asyncio.create_task(self.device.connect())
        client = await self.next_client()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(client.session.closed)
        self.assertTrue(client.stopped.is_set())
        self.assertFalse(self.device.is_connected)
        self.assertIsNone(self.device._listen_task)

    async def test_failed_initialization_reports_failure_and_closes_resources(self):
        connected = Mock()
        error = Mock()
        self.device.events.on(DeviceEvents.CONNECTED, connected)
        self.device.events.on(DeviceEvents.ERROR, error)
        factory = self.create_client

        def fail(*args, **kwargs):
            client = factory(*args, **kwargs)
            client.fail_start = True
            return client

        with patch("device.MusicAssistantClient", side_effect=fail):
            self.assertFalse(await self.device.connect())
        connected.assert_not_called()
        error.assert_called_once_with(CONFIG.identifier, "startup failed")
        self.assertTrue(self.clients[0].session.closed)
        self.assertEqual(self.clients[0].callbacks, [])
        self.assertFalse(self.device.is_connected)
        await self.device.disconnect()  # Stop the framework's pending retry.

    async def test_connect_waits_for_shared_disconnect_cleanup(self):
        client = await self.connect_ready()
        client.close_gate.clear()
        first = asyncio.create_task(self.device.disconnect())
        await client.closing.wait()
        second = asyncio.create_task(self.device.disconnect())
        reconnect = asyncio.create_task(self.device.connect())
        await asyncio.sleep(0)
        self.assertEqual(len(self.clients), 1)
        self.assertFalse(reconnect.done())
        client.close_gate.set()
        await asyncio.gather(first, second)
        replacement = await self.next_client()
        self.assertTrue(client.session.closed)
        self.assertEqual(client.disconnect_count, 1)
        replacement.ready.set()
        self.assertTrue(await reconnect)

    async def test_listener_loss_is_unhealthy_and_framework_recovers_with_fresh_client(self):
        self.device._watchdog_interval = 0.001
        self.device._reconnect_delay = 0.001
        connected = asyncio.Queue()
        self.device.events.on(DeviceEvents.CONNECTED, lambda device_id: connected.put_nowait(device_id))
        client = await self.connect_ready()
        await connected.get()
        client.lost.set()
        await client.stopped.wait()
        self.assertFalse(self.device.is_connected)
        replacement = await self.next_client()
        self.assertTrue(client.session.closed)
        self.assertEqual(client.callbacks, [])
        replacement.ready.set()
        await asyncio.wait_for(connected.get(), 1)
        self.assertTrue(self.device.is_connected)
        self.assertEqual(len(self.clients), 2)

    async def test_cancelled_disconnect_caller_does_not_abandon_cleanup(self):
        client = await self.connect_ready()
        client.close_gate.clear()
        disconnect = asyncio.create_task(self.device.disconnect())
        await client.closing.wait()
        disconnect.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await disconnect
        self.assertFalse(client.session.closed)
        joining = asyncio.create_task(self.device.disconnect())
        client.close_gate.set()
        await joining
        self.assertTrue(client.session.closed)
        self.assertEqual(client.disconnect_count, 1)
        self.assertFalse(self.device.is_connected)

    async def test_cleanup_failures_do_not_skip_listener_or_session_close(self):
        client = await self.connect_ready()
        client.fail_unsubscribe = True
        client.fail_close = True
        with self.assertLogs(level="ERROR"):
            await self.device.disconnect()
        self.assertTrue(client.stopped.is_set())
        self.assertTrue(client.session.closed)
        self.assertEqual(client.callbacks, [])
        self.assertEqual(client.disconnect_count, 1)
        await self.device.disconnect()
        self.assertFalse(self.device.is_connected)

    async def test_constructor_failure_closes_session_before_framework_owns_it(self):
        sessions = []

        def fail(_address, session, *, token):
            sessions.append(session)
            raise RuntimeError("constructor failed")

        with patch("device.MusicAssistantClient", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "constructor failed"):
                await self.device.create_client()
        self.assertTrue(sessions[0].closed)
        self.assertIsNone(self.device._session)

    async def test_late_callbacks_after_disconnect_do_not_publish_cached_state(self):
        client = await self.connect_ready()
        callbacks = list(client.callbacks)
        await self.device.disconnect()
        with patch.object(self.device, "push_update") as update:
            for callback in callbacks:
                callback(None)
        update.assert_not_called()


class DriverLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """Verify the default hub lifecycle against the integration's actual hooks."""

    async def asyncSetUp(self):
        self.clients = []

        def client_factory(*args, **kwargs):
            client = ControlledClient(*args, **kwargs)
            client.ready.set()
            self.clients.append(client)
            return client

        self.patch = patch("device.MusicAssistantClient", side_effect=client_factory)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.driver = BaseIntegrationDriver(
            device_class=Device, entity_classes=[ActivePlayersSensor], require_connection_before_registry=True
        )
        self.driver.config_manager = Mock(get=Mock(return_value=CONFIG))
        self.addAsyncCleanup(self.driver.shutdown)
        self.synced = asyncio.Event()
        original_sync = ActivePlayersSensor.sync_state

        async def sync(entity):
            await original_sync(entity)
            self.synced.set()

        self.sync_patch = patch.object(ActivePlayersSensor, "sync_state", sync)
        self.sync_patch.start()
        self.addCleanup(self.sync_patch.stop)

    async def test_initial_subscription_and_wake_overlap_refresh_without_delayed_task(self):
        await self.driver.on_subscribe_entities([ENTITY_ID])
        await asyncio.wait_for(self.synced.wait(), 1)
        entity = self.driver.api.configured_entities.get(ENTITY_ID)
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], 1)
        self.assertEqual(len(self.clients), 1)
        await self.driver.on_r2_enter_standby()
        self.assertTrue(self.clients[0].session.closed)
        self.assertIs(self.driver.api.configured_entities.get(ENTITY_ID), entity)
        self.synced.clear()
        await asyncio.gather(self.driver.on_r2_exit_standby(), self.driver.on_subscribe_entities([ENTITY_ID]))
        await asyncio.wait_for(self.synced.wait(), 1)
        self.assertEqual(len(self.clients), 2)
        self.assertEqual(entity.attributes[sensor.Attributes.STATE], sensor.States.ON)
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], 1)

    async def test_unsubscribe_removal_and_shutdown_stop_client_resources(self):
        await self.driver.on_subscribe_entities([ENTITY_ID])
        await asyncio.wait_for(self.synced.wait(), 1)
        # Unsubscribing a still-configured entity retains the framework's policy.
        await self.driver.on_unsubscribe_entities([ENTITY_ID])
        self.assertFalse(self.clients[0].session.closed)
        self.driver.api.configured_entities.remove(ENTITY_ID)
        await self.driver.on_unsubscribe_entities([ENTITY_ID])
        self.assertTrue(self.clients[0].session.closed)
        await self.driver.on_subscribe_entities([ENTITY_ID])
        self.assertEqual(len(self.clients), 2)
        self.driver.remove_device(CONFIG.identifier)
        await self.driver.shutdown()  # Also awaits cleanup of removed devices.
        self.assertTrue(self.clients[1].session.closed)
        await self.driver.on_r2_exit_standby()
        self.assertEqual(len(self.clients), 2)


class DriverEntryPointTest(unittest.IsolatedAsyncioTestCase):
    async def test_initialization_failure_still_runs_framework_shutdown(self):
        driver = Mock()
        driver.register_all_configured_devices = AsyncMock()
        driver.api.init = AsyncMock(side_effect=RuntimeError("API init failed"))
        driver.shutdown = AsyncMock()
        with (
            patch.object(driver_module, "MusicAssistantIntegrationDriver", return_value=driver),
            patch.object(driver_module, "BaseConfigManager"),
            patch.object(driver_module, "get_config_path", return_value="unused.json"),
            patch.object(driver_module.MusicAssistantSetupFlow, "create_handler"),
        ):
            with self.assertRaisesRegex(RuntimeError, "API init failed"):
                await driver_module.main()
        driver.shutdown.assert_awaited_once()

    async def test_entry_point_uses_run_and_propagates_cancellation_after_shutdown(self):
        driver = Mock()
        driver.register_all_configured_devices = AsyncMock()
        driver.api.init = AsyncMock()
        driver.run = AsyncMock(side_effect=asyncio.CancelledError())
        driver.shutdown = AsyncMock()
        with (
            patch.object(driver_module, "MusicAssistantIntegrationDriver", return_value=driver),
            patch.object(driver_module, "BaseConfigManager"),
            patch.object(driver_module, "get_config_path", return_value="unused.json"),
            patch.object(driver_module.MusicAssistantSetupFlow, "create_handler"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await driver_module.main()
        driver.run.assert_awaited_once()
        driver.shutdown.assert_awaited_once()
