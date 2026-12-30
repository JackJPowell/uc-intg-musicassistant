"""
Music Assistant Integration Driver.

Entry point for the Unfolded Circle Remote Two/3 integration.
Registers all entity classes, configures logging, and starts the API server.

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from dataclasses import dataclass

from ucapi import Entity, SetupAction, SetupDriver
from ucapi.api_definitions import SetupHandler
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, get_config_path

from const import DRIVER_ID, DeviceConfig
from device import Device
from discover import DeviceDiscovery
from media_player import MusicAssistantMediaPlayer
from player_controls import create_player_controls
from select_entity import SourceSelect
from sensor import ActivePlayersSensor, NextTrackSensor, NowPlayingSensor, QueuePositionSensor
from setup import MusicAssistantSetupFlow

_LOG = logging.getLogger("driver")


def create_player_entities(config: DeviceConfig, device: Device) -> list[Entity]:
    """Expose enabled players, including those that are temporarily offline."""
    entities: list[Entity] = []
    for player in device.players:
        if not player.enabled:
            continue
        player_id, name = player.player_id, player.name
        entities.extend(
            [
                MusicAssistantMediaPlayer(config, device, player_id, name),
                NowPlayingSensor(config, device, player_id, name),
                QueuePositionSensor(config, device, player_id, name),
                NextTrackSensor(config, device, player_id, name),
            ]
        )
        if device.get_source_list(player_id):
            entities.append(SourceSelect(config, device, player_id, name))
        entities.extend(create_player_controls(config, device, player))
    return entities


@dataclass
class _SetupRegistration:
    """Shared lifetime for setup tasks, including long-lived child tasks."""

    active: bool = True


class MusicAssistantIntegrationDriver(BaseIntegrationDriver[Device, DeviceConfig]):
    """Keep bulk setup inventory changes out of ucapi's bounded event queue."""

    def __init__(self, *args, **kwargs):
        self._bulk_setup: ContextVar[_SetupRegistration | None] = ContextVar("musicassistant_bulk_setup", default=None)
        super().__init__(*args, **kwargs)

    @property
    def _suppress_setup_notifications(self) -> bool:
        scope = self._bulk_setup.get()
        return scope is not None and scope.active

    def wrap_setup_handler(self, handler: SetupHandler) -> SetupHandler:
        """Silence lifecycle announcements only in setup and its child tasks.

        The Remote fetches the complete inventory after setup. Announcing each
        entity while building that inventory can fill ucapi 0.8.0's 100-message
        queue and drop setup-complete. Context-local state leaves concurrent
        runtime discovery alone and is reset even on cancellation or failure.
        """

        async def handle(message: SetupDriver) -> SetupAction:
            scope = _SetupRegistration()
            token = self._bulk_setup.set(scope)
            try:
                return await handler(message)
            finally:
                # Watchdogs/listeners inherit the context and can outlive setup.
                # Expire their shared scope as well as resetting this task's value.
                scope.active = False
                self._bulk_setup.reset(token)

        return handle

    def register_available_entities(self, device_config: DeviceConfig, device: Device) -> None:
        """Register the full setup inventory without a per-entity event burst."""
        if not self._suppress_setup_notifications:
            super().register_available_entities(device_config, device)
            return
        entities = self.create_entities(device_config, device)
        self.add_entities(entities, skip_existing=False, notify=False)
        _LOG.info("Registered %d entities for %s during setup", len(entities), device_config.identifier)

    def add_entity(self, entity: Entity, *, notify: bool = True) -> None:
        """Preserve runtime announcements while silencing setup additions."""
        super().add_entity(entity, notify=notify and not self._suppress_setup_notifications)

    def remove_entity(self, entity_id: str, *, notify: bool = True) -> None:
        """Also silence the old inventory removed during credential updates."""
        super().remove_entity(entity_id, notify=notify and not self._suppress_setup_notifications)


async def main() -> None:
    """Start the Music Assistant integration driver."""
    BaseIntegrationDriver.configure_logging()

    # BaseIntegrationDriver manages one Device per configured MA server and
    # auto-registers entity instances as they are created.
    # require_connection_before_registry=True ensures entities are only registered
    # after connect_client() has loaded initial state and populated device.players.
    #
    # The player factory filters disabled players before creating any entities.
    driver = MusicAssistantIntegrationDriver(
        device_class=Device,
        entity_classes=[
            create_player_entities,
            # One server-level sensor: how many players are currently playing
            ActivePlayersSensor,
        ],
        require_connection_before_registry=True,
        driver_id=DRIVER_ID,
    )

    driver.config_manager = BaseConfigManager(
        get_config_path(driver.api.config_dir_path),
        driver.on_device_added,
        driver.on_device_removed,
        config_class=DeviceConfig,
    )

    try:
        # Load any previously configured MA servers
        await driver.register_all_configured_devices()

        # Discover MA servers via Zeroconf (_mass._tcp.local.).
        discovery = DeviceDiscovery(timeout=4)
        setup_handler = driver.wrap_setup_handler(MusicAssistantSetupFlow.create_handler(driver, discovery=discovery))

        await driver.api.init("driver.json", setup_handler)
        await driver.run()
    finally:
        # Also clean up if registration or API initialization fails before run().
        await driver.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
