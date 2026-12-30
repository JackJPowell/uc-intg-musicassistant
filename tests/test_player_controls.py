"""Behavioral coverage for player controls and grouped-queue routing."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import ucapi
from music_assistant_models.enums import PlaybackState, RepeatMode
from music_assistant_models.player import PlayerOption, PlayerOptionEntry, PlayerOptionType
from ucapi import button, media_player, number, select, sensor, switch
from ucapi.media_player import BrowseOptions
from ucapi_framework import BaseIntegrationDriver

from const import DeviceConfig
from device import Device
from driver import create_player_entities
from media_player import MusicAssistantMediaPlayer
from player_controls import create_player_controls
from select_entity import SourceSelect
from sensor import NextTrackSensor


class Players(dict):
    def __iter__(self):
        return iter(self.values())


def player(player_id, name="Kitchen", **kwargs):
    return SimpleNamespace(
        **{
            "player_id": player_id,
            "name": name,
            "provider": "sonos",
            "available": True,
            "enabled": True,
            "active_source": None,
            "source_list": [],
            "synced_to": None,
            "active_group": None,
            "can_group_with": set(),
            "group_members": [],
            "static_group_members": [],
            "options": [],
            "sound_mode_list": [],
            "active_sound_mode": None,
            **kwargs,
        }
    )


def queue(queue_id, **kwargs):
    return SimpleNamespace(
        **{
            "queue_id": queue_id,
            "available": True,
            "items": 3,
            "shuffle_enabled": False,
            "repeat_mode": RepeatMode.OFF,
            "crossfade_enabled": False,
            "crossfade_available": True,
            "autoplay_enabled": False,
            "smart_shuffle_active": False,
            "current_item": SimpleNamespace(name="Current track", media_item=None),
            "next_item": SimpleNamespace(name="Next track", media_item=None),
            "state": PlaybackState.PLAYING,
            **kwargs,
        }
    )


class PlayerControlsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = DeviceConfig("server", "Music Assistant", "http://music-assistant:8095")
        self.device = Device(self.cfg, asyncio.get_running_loop())
        self.driver = BaseIntegrationDriver(device_class=Device, entity_classes=[])
        self.addAsyncCleanup(self.driver.shutdown)
        self.player = player("kitchen")
        self.queues = {"kitchen": queue("kitchen"), "bedroom": queue("bedroom")}
        self.client = SimpleNamespace(
            players=Players(kitchen=self.player, bedroom=player("bedroom", "Bedroom")),
            player_queues=SimpleNamespace(get=self.queues.get, crossfade=AsyncMock(), autoplay=AsyncMock()),
            server_info=SimpleNamespace(schema_version=101),
            connection=SimpleNamespace(connected=True),
            disconnect=AsyncMock(),
            send_command=AsyncMock(),
        )
        self.device._client = self.client
        self.device._is_connected = True
        self.device._init_ready.set()
        self.device._listen_task = asyncio.create_task(asyncio.Event().wait())
        self.addAsyncCleanup(self.device.disconnect)

    def entities(self):
        entities = create_player_controls(self.cfg, self.device, self.player)
        for entity in entities:
            self.register(entity)
        return {entity.id.rsplit(".", 1)[-1]: entity for entity in entities}

    async def test_source_select_publishes_initial_options_to_remote(self):
        self.player.source_list = [
            SimpleNamespace(id="kitchen", name="Music Assistant Queue", passive=False),
            SimpleNamespace(id="tv", name="TV", passive=True),
        ]
        self.player.active_source = "kitchen"
        entity = self.register(SourceSelect(self.cfg, self.device, "kitchen", "Kitchen"))
        published = Mock()
        self.driver.api.configured_entities.add_listener(ucapi.Events.ENTITY_ATTRIBUTES_UPDATED, published)

        await entity.sync_state()

        published.assert_called_once_with(
            entity.id,
            ucapi.EntityTypes.SELECT,
            {
                select.Attributes.STATE: select.States.ON,
                select.Attributes.OPTIONS: ["Music Assistant Queue"],
                select.Attributes.CURRENT_OPTION: "Music Assistant Queue",
            },
        )
        self.assertEqual(entity.select_options, ["Music Assistant Queue"])
        published.reset_mock()
        await entity.sync_state()
        published.assert_not_called()

        self.player.source_list = []
        self.player.active_source = None
        await entity.sync_state()
        published.assert_called_once_with(
            entity.id,
            ucapi.EntityTypes.SELECT,
            {
                select.Attributes.STATE: select.States.UNAVAILABLE,
                select.Attributes.OPTIONS: [],
                select.Attributes.CURRENT_OPTION: "",
            },
        )

    async def test_entity_factory_skips_all_controls_for_disabled_players_but_keeps_offline_players(self):
        self.player.enabled = False
        self.player.source_list = [SimpleNamespace(name="Music Assistant Queue", passive=False)]
        offline = self.client.players["bedroom"]
        offline.available = False
        offline.source_list = [SimpleNamespace(name="Music Assistant Queue", passive=False)]

        entities = create_player_entities(self.cfg, self.device)
        ids = {entity.id for entity in entities}
        self.assertFalse(any(".kitchen" in entity_id for entity_id in ids))
        self.assertIn("media_player.server.bedroom", ids)
        self.assertIn("select.server.bedroom_source", ids)
        self.assertIn("sensor.server.bedroom_now_playing", ids)
        self.assertIn("sensor.server.bedroom_queue_pos", ids)
        self.assertIn("sensor.server.bedroom_next_track", ids)
        self.assertIn("button.server.bedroom_clear_queue", ids)
        self.assertIn("switch.server.bedroom_shuffle", ids)
        self.assertIn("select.server.bedroom_repeat", ids)
        self.assertEqual(self.device.get_ucapi_state("bedroom"), media_player.States.UNAVAILABLE)

    async def test_entity_factory_handles_all_players_disabled(self):
        for item in self.client.players:
            item.enabled = False
        self.assertEqual(create_player_entities(self.cfg, self.device), [])

    def register(self, entity):
        self.driver.add_entity(entity, notify=False)
        self.driver.api.configured_entities.add(entity)
        return entity

    async def command(self, entity, command, params=None):
        return await entity.command(command, params, websocket=None)

    async def test_factory_adds_expected_controls_with_unique_ids(self):
        entities = self.entities()
        self.assertEqual(
            set(entities),
            {
                "kitchen_shuffle",
                "kitchen_repeat",
                "kitchen_clear_queue",
                "kitchen_resume",
                "kitchen_favorite",
                "kitchen_transfer_queue",
                "kitchen_crossfade",
                "kitchen_autoplay",
            },
        )
        self.assertEqual(len({entity.id for entity in entities.values()}), len(entities))

    async def test_switch_reports_confirmed_state_and_toggle_does_not_optimistically_change_it(self):
        entity = self.entities()["kitchen_shuffle"]
        await entity.sync_state()
        self.assertEqual(entity.state, switch.States.OFF)
        self.assertEqual(await self.command(entity, switch.Commands.TOGGLE), ucapi.StatusCodes.OK)
        self.client.send_command.assert_awaited_once_with(
            "player_queues/shuffle", queue_id="kitchen", shuffle_enabled=True
        )
        self.assertEqual(entity.state, switch.States.OFF)
        self.queues["kitchen"].shuffle_enabled = True
        await entity.sync_state()
        self.assertEqual(entity.state, switch.States.ON)

    async def test_server_version_and_capabilities_gate_queue_switches(self):
        self.client.server_info.schema_version = 31
        self.assertNotIn("kitchen_crossfade", self.entities())
        self.assertNotIn("kitchen_autoplay", self.entities())
        self.client.server_info.schema_version = 101
        self.queues["kitchen"].crossfade_available = False
        entity = self.entities()["kitchen_crossfade"]
        await entity.sync_state()
        self.assertEqual(entity.state, switch.States.UNAVAILABLE)
        self.assertEqual(await self.command(entity, switch.Commands.ON), ucapi.StatusCodes.SERVICE_UNAVAILABLE)
        self.client.player_queues.crossfade.assert_not_awaited()

    async def test_crossfade_and_autoplay_use_client_api(self):
        for key in ("crossfade", "autoplay"):
            entity = self.entities()[f"kitchen_{key}"]
            self.assertEqual(await self.command(entity, switch.Commands.ON), ucapi.StatusCodes.OK)
            getattr(self.client.player_queues, key).assert_awaited_once_with("kitchen", True)

    async def test_follower_controls_and_sensor_read_and_write_leaders_queue(self):
        self.player.active_source = "bedroom"
        self.player.synced_to = "bedroom"
        entity = self.entities()["kitchen_repeat"]
        await self.command(entity, select.Commands.SELECT_OPTION, {"option": "All"})
        self.client.send_command.assert_awaited_with("player_queues/repeat", queue_id="bedroom", repeat_mode="all")
        self.queues["bedroom"].next_item.name = "Leader's next track"
        entity = self.register(NextTrackSensor(self.cfg, self.device, "kitchen", "Kitchen"))
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Leader's next track")
        self.player.active_source = None
        self.assertIs(self.device.get_queue("kitchen"), self.queues["bedroom"])

    async def test_external_source_does_not_expose_inactive_queue(self):
        self.player.active_source = "spotify-connect"
        entities = self.entities()
        await entities["kitchen_shuffle"].sync_state()
        self.assertEqual(entities["kitchen_shuffle"].state, switch.States.UNAVAILABLE)
        self.assertEqual(
            await self.command(entities["kitchen_clear_queue"], button.Commands.PUSH),
            ucapi.StatusCodes.SERVICE_UNAVAILABLE,
        )
        self.client.send_command.assert_not_awaited()

    async def test_repeat_navigation_and_invalid_option(self):
        entity = self.entities()["kitchen_repeat"]
        self.queues["kitchen"].repeat_mode = RepeatMode.ALL
        self.assertEqual(await self.command(entity, select.Commands.SELECT_NEXT), ucapi.StatusCodes.OK)
        self.client.send_command.assert_awaited_with("player_queues/repeat", queue_id="kitchen", repeat_mode="off")
        self.assertEqual(
            await self.command(entity, select.Commands.SELECT_OPTION, {"option": "invalid"}),
            ucapi.StatusCodes.BAD_REQUEST,
        )

    async def test_transfer_disambiguates_duplicate_names_and_rechecks_destinations(self):
        self.client.players["bedroom"].name = "Speaker"
        self.client.players["office"] = player("office", "Speaker")
        self.queues["office"] = queue("office")
        entity = self.entities()["kitchen_transfer_queue"]
        await entity.sync_state()
        self.assertIn("Speaker [bedroom]", entity.select_options)
        self.assertEqual(
            await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Speaker [bedroom]"}),
            ucapi.StatusCodes.OK,
        )
        self.client.send_command.assert_awaited_with(
            "player_queues/transfer", source_queue_id="kitchen", target_queue_id="bedroom", auto_play=None
        )
        self.assertEqual(entity.current_option, "Choose destination…")
        self.client.players["bedroom"].available = False
        self.assertEqual(
            await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Speaker [bedroom]"}),
            ucapi.StatusCodes.BAD_REQUEST,
        )

    async def test_grouping_filters_compatibility_and_can_ungroup(self):
        self.player.can_group_with = {"sonos"}
        self.client.players["cast"] = player("cast", "Cast", provider="chromecast")
        entity = self.entities()["kitchen_group"]
        await entity.sync_state()
        self.assertEqual(entity.select_options, ["Not grouped", "Bedroom"])
        self.assertEqual(
            await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Bedroom"}), ucapi.StatusCodes.OK
        )
        self.client.send_command.assert_awaited_with("players/cmd/group", player_id="kitchen", target_player="bedroom")
        self.player.synced_to = "bedroom"
        await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Not grouped"})
        self.client.send_command.assert_awaited_with("players/cmd/ungroup", player_id="kitchen")

    async def test_fixed_group_member_cannot_be_removed(self):
        self.player.synced_to = "bedroom"
        self.client.players["bedroom"].static_group_members = ["kitchen"]
        with self.assertRaisesRegex(ValueError, "fixed group"):
            await self.device.join_group("kitchen", "")
        self.client.send_command.assert_not_awaited()

    async def test_buttons_route_actions_and_empty_queue_disables_them(self):
        entities = self.entities()
        self.client.players.add_currently_playing_to_favorites = AsyncMock()
        self.assertEqual(await self.command(entities["kitchen_favorite"], button.Commands.PUSH), ucapi.StatusCodes.OK)
        self.client.players.add_currently_playing_to_favorites.assert_awaited_once_with("kitchen")
        for key, endpoint in (("clear_queue", "clear"), ("resume", "resume")):
            self.assertEqual(await self.command(entities[f"kitchen_{key}"], button.Commands.PUSH), ucapi.StatusCodes.OK)
            self.client.send_command.assert_awaited_with(f"player_queues/{endpoint}", queue_id="kitchen")
        self.queues["kitchen"].items = 0
        self.assertEqual(
            await self.command(entities["kitchen_clear_queue"], button.Commands.PUSH),
            ucapi.StatusCodes.SERVICE_UNAVAILABLE,
        )

    async def test_unavailable_player_and_disconnect_prevent_commands(self):
        entity = self.entities()["kitchen_shuffle"]
        self.player.available = False
        self.assertEqual(await self.command(entity, switch.Commands.ON), ucapi.StatusCodes.SERVICE_UNAVAILABLE)
        self.player.available = True
        self.client.connection.connected = False
        self.assertEqual(await self.command(entity, switch.Commands.ON), ucapi.StatusCodes.SERVICE_UNAVAILABLE)
        self.client.send_command.assert_not_awaited()

    async def test_hardware_option_types_are_exposed_with_reported_bounds_and_names(self):
        self.player.options = [
            PlayerOption(key="night", name="Night mode", type=PlayerOptionType.BOOLEAN, value=False),
            PlayerOption(
                key="bass", name="Bass", type=PlayerOptionType.INTEGER, value=0, min_value=-10, max_value=10, step=2
            ),
            PlayerOption(
                key="mode",
                name="Equalizer",
                type=PlayerOptionType.STRING,
                value="flat",
                options=[
                    PlayerOptionEntry("flat", "Flat", PlayerOptionType.STRING, "flat"),
                    PlayerOptionEntry("speech", "Speech", PlayerOptionType.STRING, "speech"),
                ],
            ),
            PlayerOption(key="serial", name="Serial", type=PlayerOptionType.STRING, value="abc", read_only=True),
            PlayerOption(key="text", name="Free text", type=PlayerOptionType.STRING, value=""),
        ]
        entities = self.entities()
        self.assertNotIn("kitchen_option_serial", entities)
        self.assertNotIn("kitchen_option_text", entities)
        entity = entities["kitchen_option_bass"]
        self.assertEqual(entity.options[number.Options.MIN], -10)
        self.assertEqual(entity.options[number.Options.MAX], 10)
        self.assertEqual(await self.command(entity, number.Commands.SET_VALUE, {"value": 4}), ucapi.StatusCodes.OK)
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="bass", option_value=4
        )
        await self.command(entities["kitchen_option_night"], switch.Commands.ON)
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="night", option_value=True
        )
        await self.command(entities["kitchen_option_mode"], select.Commands.SELECT_OPTION, {"option": "Speech"})
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="mode", option_value="speech"
        )

    async def test_number_validates_nan_bounds_integer_and_steps_then_clamps_increment(self):
        option = PlayerOption(
            key="bass", name="Bass", type=PlayerOptionType.INTEGER, value=10, min_value=-10, max_value=10, step=2
        )
        self.player.options = [option]
        entity = self.entities()["kitchen_option_bass"]
        for value in (float("nan"), float("inf"), True, "2", 11, 3, 2.5, None):
            self.assertEqual(
                await self.command(entity, number.Commands.SET_VALUE, {"value": value}), ucapi.StatusCodes.BAD_REQUEST
            )
        self.client.send_command.assert_not_awaited()
        self.assertEqual(await self.command(entity, number.Commands.INCREMENT), ucapi.StatusCodes.OK)
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="bass", option_value=10
        )
        option.read_only = True
        self.assertEqual(
            await self.command(entity, number.Commands.SET_VALUE, {"value": 0}), ucapi.StatusCodes.SERVICE_UNAVAILABLE
        )

    async def test_removed_option_becomes_unavailable_without_stale_writes(self):
        self.player.options = [PlayerOption(key="night", name="Night mode", type=PlayerOptionType.BOOLEAN, value=True)]
        entity = self.entities()["kitchen_option_night"]
        self.player.options.clear()
        await entity.sync_state()
        self.assertEqual(entity.state, switch.States.UNAVAILABLE)
        self.assertEqual(await self.command(entity, switch.Commands.OFF), ucapi.StatusCodes.SERVICE_UNAVAILABLE)
        self.client.send_command.assert_not_awaited()

    async def test_sound_mode_and_next_track_follow_updates(self):
        self.player.sound_mode_list = [SimpleNamespace(id="movie", name="Movie", passive=False)]
        entity = self.entities()["kitchen_sound_mode"]
        await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Movie"})
        self.client.send_command.assert_awaited_with(
            "players/cmd/select_sound_mode", player_id="kitchen", sound_mode="movie"
        )
        entity = self.register(NextTrackSensor(self.cfg, self.device, "kitchen", "Kitchen"))
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Next track")
        self.queues["kitchen"].next_item = None
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.STATE], sensor.States.UNAVAILABLE)
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "")

    async def test_multiple_options_and_changed_choices_do_not_use_stale_keys(self):
        first = PlayerOption(key="night", name="Night", type=PlayerOptionType.BOOLEAN, value=False)
        second = PlayerOption(key="loudness", name="Loudness", type=PlayerOptionType.BOOLEAN, value=False)
        self.player.options = [first, second]
        entities = self.entities()
        await self.command(entities["kitchen_option_night"], switch.Commands.ON)
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="night", option_value=True
        )
        await self.command(entities["kitchen_option_loudness"], switch.Commands.ON)
        self.client.send_command.assert_awaited_with(
            "players/cmd/set_option", player_id="kitchen", option_key="loudness", option_value=True
        )

    async def test_float_steps_and_removed_choices_are_validated_against_current_options(self):
        numeric = PlayerOption(
            key="balance",
            name="Balance",
            type=PlayerOptionType.FLOAT,
            value=0.0,
            min_value=-1.0,
            max_value=1.0,
            step=0.1,
        )
        choice = PlayerOption(
            key="mode",
            name="Mode",
            type=PlayerOptionType.STRING,
            value="a",
            options=[
                PlayerOptionEntry("a", "Normal", PlayerOptionType.STRING, "a"),
                PlayerOptionEntry("b", "Normal", PlayerOptionType.STRING, "b"),
            ],
        )
        self.player.options = [numeric, choice]
        entities = self.entities()
        self.assertEqual(
            await self.command(entities["kitchen_option_balance"], number.Commands.SET_VALUE, {"value": 0.3}),
            ucapi.StatusCodes.OK,
        )
        entity = entities["kitchen_option_mode"]
        await entity.sync_state()
        self.assertEqual(entity.select_options, ["Normal [a]", "Normal [b]"])
        choice.options.pop()
        self.assertEqual(
            await self.command(entity, select.Commands.SELECT_OPTION, {"option": "Normal [b]"}),
            ucapi.StatusCodes.BAD_REQUEST,
        )

    async def test_smart_shuffle_and_server_downgrade_disable_unsupported_controls(self):
        entities = self.entities()
        self.queues["kitchen"].smart_shuffle_active = True
        self.assertEqual(
            await self.command(entities["kitchen_shuffle"], switch.Commands.TOGGLE),
            ucapi.StatusCodes.SERVICE_UNAVAILABLE,
        )
        self.client.server_info.schema_version = 31
        self.assertEqual(
            await self.command(entities["kitchen_autoplay"], switch.Commands.ON), ucapi.StatusCodes.SERVICE_UNAVAILABLE
        )
        self.client.player_queues.autoplay.assert_not_awaited()

    async def test_follower_browses_and_plays_existing_leader_queue_item(self):
        self.player.synced_to = "bedroom"
        self.queues["bedroom"].current_item = None
        self.client.player_queues.get_queue_items = AsyncMock(return_value=[])
        self.client.player_queues.play_index = AsyncMock()
        self.client.player_queues.play_media = AsyncMock()
        entity = MusicAssistantMediaPlayer(self.cfg, self.device, "kitchen", "Kitchen")
        self.register(entity)

        result = await entity.browse(BrowseOptions(media_id="current-queue"))
        self.assertEqual(result.media.items, [])
        self.client.player_queues.get_queue_items.assert_awaited_once_with(queue_id="bedroom", offset=0, limit=10)
        self.assertEqual(
            await self.command(
                entity, media_player.Commands.PLAY_MEDIA, {"media_id": "queue-item:bedroom/unique-item"}
            ),
            ucapi.StatusCodes.OK,
        )
        self.client.player_queues.play_index.assert_awaited_once_with(queue_id="bedroom", index="unique-item")
        self.client.player_queues.play_media.assert_not_awaited()

        # A source/group change after browsing must not play an old queue.
        self.player.synced_to = None
        self.assertEqual(
            await self.command(
                entity, media_player.Commands.PLAY_MEDIA, {"media_id": "queue-item:bedroom/unique-item"}
            ),
            ucapi.StatusCodes.BAD_REQUEST,
        )
        self.assertEqual(self.client.player_queues.play_index.await_count, 1)

    async def test_external_source_has_empty_queue_browser(self):
        self.player.active_source = "line_in"
        self.client.player_queues.get_queue_items = AsyncMock()
        entity = MusicAssistantMediaPlayer(self.cfg, self.device, "kitchen", "Kitchen")
        self.register(entity)
        result = await entity.browse(BrowseOptions(media_id="current-queue"))
        self.assertEqual(result.media.items, [])
        self.client.player_queues.get_queue_items.assert_not_awaited()

    async def test_library_playback_still_uses_play_media(self):
        self.client.player_queues.play_media = AsyncMock()
        entity = MusicAssistantMediaPlayer(self.cfg, self.device, "kitchen", "Kitchen")
        self.register(entity)
        self.assertEqual(
            await self.command(entity, media_player.Commands.PLAY_MEDIA, {"media_id": "library://track/123"}),
            ucapi.StatusCodes.OK,
        )
        self.client.player_queues.play_media.assert_awaited_once_with(queue_id="kitchen", media="library://track/123")
