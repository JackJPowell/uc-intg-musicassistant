"""
Music Assistant Device Module.

Manages the WebSocket connection to a Music Assistant server and keeps local
state for all MA players and queues.  Entity classes subscribe to this device
and receive push updates via the ucapi-framework DeviceEvents.UPDATE event
whenever player or queue state changes.

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

from __future__ import annotations

import asyncio
import logging
from asyncio import AbstractEventLoop
from collections.abc import Callable
from typing import Any

import aiohttp
from music_assistant_client import MusicAssistantClient
from music_assistant_models.enums import EventType
from music_assistant_models.player import Player
from music_assistant_models.player_queue import PlayerQueue
from ucapi import media_player
from ucapi_framework import BaseConfigManager, ExternalClientDevice

from artwork import get_image_url
from const import MA_REPEAT_MAP, MA_STATE_MAP, UC_REPEAT_MAP, DeviceConfig
from ma_connection import wait_for_initial_state

_LOG = logging.getLogger(__name__)


class Device(ExternalClientDevice):
    """
    Represents one Music Assistant server.

    One Device instance is created per configured MA server.  It maintains a
    persistent WebSocket connection via ``music-assistant-client`` and keeps a
    live snapshot of all player and queue objects.

    Entity instances (MediaPlayer, Select, Sensor…) call the helpers defined
    here to read current state and issue commands.

    ExternalClientDevice lifecycle:
      create_client()        → instantiates MusicAssistantClient
      connect_client()       → subscribes events, starts start_listening() task,
                               awaits init_ready so players are populated on return
      disconnect_client()    → calls client.disconnect()
      check_client_connected() → returns client.connection.connected
    The framework watchdog polls check_client_connected() and triggers
    reconnect automatically when the connection drops.
    """

    def __init__(
        self,
        device_config: DeviceConfig,
        loop: AbstractEventLoop | None,
        config_manager: BaseConfigManager | None = None,
        driver=None,
    ) -> None:
        super().__init__(
            device_config=device_config,
            loop=loop,
            config_manager=config_manager,
            driver=driver,
            # Watchdog checks check_client_connected() every 30 s and reconnects
            # automatically if the MA WebSocket drops.
            enable_watchdog=True,
            watchdog_interval=30,
            reconnect_delay=1,
            reconnect_max_delay=30,
            reconnect_backoff_factor=2,
            max_reconnect_attempts=0,  # infinite retries
        )

        self._init_ready: asyncio.Event = asyncio.Event()
        self._listen_task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._unsubscribers: list[Callable[[], None]] = []

    # =========================================================================
    # Properties
    # =========================================================================

    @property
    def identifier(self) -> str:
        """Return the server identifier."""
        return self._device_config.identifier

    @property
    def name(self) -> str:
        """Return the server friendly name."""
        return self._device_config.name

    @property
    def address(self) -> str | None:
        """Return the server URL."""
        return self._device_config.address

    @property
    def log_id(self) -> str:
        """Return a log identifier."""
        return self.name or self.identifier

    @property
    def players(self) -> list[Player]:
        """Return all known MA players."""
        client: MusicAssistantClient | None = self._client
        if client is None:
            return []
        return list(client.players)

    @property
    def player_ids(self) -> list[str]:
        """Return all known MA player IDs."""
        return [p.player_id for p in self.players]

    @property
    def client(self) -> MusicAssistantClient | None:
        """Return the underlying MA client (for browser use)."""
        return self._client

    def get_player(self, player_id: str) -> Player | None:
        """Return a Player by its MA player_id."""
        if self._client is None:
            return None
        return self._client.players.get(player_id)

    def get_queue(self, queue_id: str) -> PlayerQueue | None:
        """Return the active MA queue for a player, including grouped followers.

        An external source must not expose the player's inactive local queue.
        A player with no selected source falls back to its own queue.
        """
        if self._client is None:
            return None
        player = self.get_player(queue_id)
        if player is not None:
            source = player.active_source
            if source:
                return self._client.player_queues.get(source)
            parent = player.synced_to or player.active_group
            if parent:
                leader = self.get_player(parent)
                return self._client.player_queues.get((leader.active_source if leader else None) or parent)
        return self._client.player_queues.get(queue_id)

    def queue_id(self, player_id: str) -> str:
        """Resolve queue commands against the same snapshot used by the UI."""
        queue = self.get_queue(player_id)
        if queue is None or not queue.available:
            raise ValueError("This player has no active Music Assistant queue")
        return queue.queue_id

    def get_player_option(self, player_id: str, key: str) -> Any | None:
        """Read a current advertised option rather than retaining a stale model."""
        player = self.get_player(player_id)
        return next((option for option in getattr(player, "options", ()) if option.key == key), None)

    def get_target_players(self, player_id: str, *, grouping: bool = False) -> list[Player]:
        """Return available destinations, respecting grouping compatibility."""
        player = self.get_player(player_id)
        if player is None:
            return []
        result = []
        for target in self.players:
            if target.player_id == player_id or not target.available or not target.enabled:
                continue
            if target.synced_to or target.active_group:
                continue
            if grouping:
                compatible = player.can_group_with
                if target.player_id not in compatible and target.provider not in compatible:
                    continue
                # Do not create a cycle by joining a leader to its own member.
                if target.player_id in player.group_members:
                    continue
            else:
                queue = self.get_queue(player_id)
                if queue is not None and target.player_id == queue.queue_id:
                    continue
                target_queue = self._client.player_queues.get(target.player_id)
                if target_queue is None or not target_queue.available:
                    continue
            result.append(target)
        return result

    # =========================================================================
    # ExternalClientDevice hooks
    # =========================================================================

    async def create_client(self) -> MusicAssistantClient:
        """Instantiate the MA client (no connection yet)."""
        if not self.address:
            raise ValueError("No server address configured")
        token = self._device_config.token or None
        # Own the session independently so a failed client close cannot leak it.
        session = aiohttp.ClientSession()
        try:
            client = MusicAssistantClient(self.address, session, token=token)
        except BaseException:
            # The framework has not received this client or session yet.
            await session.close()
            raise
        self._session = session
        return client

    async def connect_client(self) -> None:
        """
        Subscribe to MA events and start the listening task.

        ``start_listening()`` is the only MA call that fetches initial player/queue
        state (via ``fetch_initial_state()``).  We launch it as a background task,
        then await ``init_ready`` so that ``client.players`` is populated before
        the framework marks the device as connected and registers entities.
        """
        client: MusicAssistantClient = self._client
        _LOG.info("[%s] Connecting to %s", self.log_id, self.address)

        self._init_ready.clear()

        self._unsubscribers.append(
            client.subscribe(
                self._on_player_event,
                (
                    EventType.PLAYER_ADDED,
                    EventType.PLAYER_UPDATED,
                    EventType.PLAYER_REMOVED,
                ),
            )
        )
        self._unsubscribers.append(
            client.subscribe(
                self._on_queue_event,
                (EventType.QUEUE_ADDED, EventType.QUEUE_UPDATED),
            )
        )

        # start_listening() connects, fetches all state, sets init_ready, then blocks.
        # Run it in the background so we can await init_ready here.
        self._listen_task = asyncio.create_task(client.start_listening(init_ready=self._init_ready))

        # The framework owns retries and cleans up failed/cancelled attempts.
        await wait_for_initial_state(self._listen_task, self._init_ready)

        _LOG.info("[%s] Connected – %d players found", self.log_id, len(self.players))
        # Existing entities receive this update. Newly registered subscriptions
        # receive their initial state through the framework's refresh path.
        self.push_update()

    async def disconnect_client(self) -> None:
        """Stop the listening task and disconnect the MA client."""
        self._init_ready.clear()
        unsubscribers, self._unsubscribers = self._unsubscribers, []
        for unsubscribe in unsubscribers:
            try:
                unsubscribe()
            except Exception:  # pylint: disable=broad-except
                _LOG.exception("[%s] Failed to remove MA event subscription", self.log_id)
        task = self._listen_task
        self._listen_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                # Expected when stopping our listener; preserve caller cancellation.
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            except Exception:  # pylint: disable=broad-except
                _LOG.exception("[%s] MA listener failed during cleanup", self.log_id)
        client: MusicAssistantClient | None = self._client
        if client is not None:
            await client.disconnect()

    async def cleanup_resources(self) -> None:
        """Close our session after the framework has stopped the client transport."""
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    def check_client_connected(self) -> bool:
        """Return True once the live listener has loaded initial state."""
        client: MusicAssistantClient | None = self._client
        return (
            client is not None
            and client.connection.connected
            and self._init_ready.is_set()
            and self._listen_task is not None
            and not self._listen_task.done()
        )

    # =========================================================================
    # MA event handlers
    # =========================================================================

    def _on_player_event(self, _event: Any) -> None:
        """Handle player_added / player_updated / player_removed events."""
        if self.check_client_connected():
            self.push_update()

    def _on_queue_event(self, _event: Any) -> None:
        """Handle queue_added / queue_updated events."""
        if self.check_client_connected():
            self.push_update()

    # =========================================================================
    # Derived state helpers (used by entity sync_state)
    # =========================================================================

    def get_ucapi_state(self, player_id: str) -> media_player.States:
        """Map an MA player's state to a ucapi media_player.States value."""
        player = self.get_player(player_id)
        if player is None:
            return media_player.States.UNAVAILABLE
        if not player.available or not player.enabled:
            return media_player.States.UNAVAILABLE
        if player.powered is False:
            return media_player.States.OFF

        queue = self.get_queue(player_id)
        if queue is not None:
            state_str = MA_STATE_MAP.get(queue.state.value, "UNKNOWN")
        else:
            state_str = MA_STATE_MAP.get(player.playback_state.value, "UNKNOWN")

        return media_player.States(state_str)

    def get_media_info(self, player_id: str) -> dict[str, Any]:
        """
        Return a dict of current media metadata for a player.

        Keys correspond to ucapi MediaPlayer Attribute names.
        """
        info: dict[str, Any] = {}
        queue = self.get_queue(player_id)
        if queue is None:
            return info

        current = queue.current_item
        if current is None:
            return info

        media_item = current.media_item
        if media_item is not None:
            info["media_title"] = getattr(media_item, "name", current.name) or current.name
            artists = getattr(media_item, "artists", None)
            if artists:
                info["media_artist"] = "/".join(a.name for a in artists if a.name)
            album = getattr(media_item, "album", None)
            if album:
                info["media_album"] = getattr(album, "name", None)
            duration = getattr(media_item, "duration", None) or current.duration
            if duration:
                info["media_duration"] = int(duration)
        else:
            info["media_title"] = current.name

        elapsed = queue.corrected_elapsed_time
        if elapsed is not None:
            info["media_position"] = int(elapsed)

        image = current.image
        if image is None and media_item is not None:
            image = getattr(media_item, "image", None)
        if image is not None and self._client is not None:
            try:
                info["media_image_url"] = get_image_url(self._client, image)
            except Exception:  # pylint: disable=broad-except
                pass

        try:
            mt = current.media_type.value.upper()
            _mt_map = {
                "TRACK": "MUSIC",
                "RADIO": "RADIO",
                "PODCAST_EPISODE": "MUSIC",
                "AUDIOBOOK": "MUSIC",
                "UNKNOWN": "MUSIC",
            }
            info["media_type"] = _mt_map.get(mt, "MUSIC")
        except Exception:  # pylint: disable=broad-except
            pass

        return info

    def get_repeat_mode(self, player_id: str) -> media_player.RepeatMode:
        """Return the ucapi RepeatMode for the given player's queue."""
        queue = self.get_queue(player_id)
        if queue is None:
            return media_player.RepeatMode.OFF
        ucapi_repeat = MA_REPEAT_MAP.get(queue.repeat_mode.value, "OFF")
        return media_player.RepeatMode(ucapi_repeat)

    def get_shuffle(self, player_id: str) -> bool:
        """Return shuffle state for the given player's queue."""
        queue = self.get_queue(player_id)
        return queue.shuffle_enabled if queue else False

    def get_source_list(self, player_id: str) -> list[str]:
        """Return the list of available sources for a player."""
        player = self.get_player(player_id)
        if player is None:
            return []
        return [s.name for s in player.source_list if not s.passive]

    def get_active_source(self, player_id: str) -> str | None:
        """Return the active source name for a player."""
        player = self.get_player(player_id)
        if player is None:
            return None
        if player.active_source is None:
            return None
        for src in player.source_list:
            if src.id == player.active_source:
                return src.name
        return player.active_source

    def get_sound_mode_list(self, player_id: str) -> list[str]:
        """Return available sound modes for a player."""
        player = self.get_player(player_id)
        if player is None:
            return []
        return [sm.name for sm in player.sound_mode_list if not sm.passive]

    def get_active_sound_mode(self, player_id: str) -> str | None:
        """Return active sound mode name for a player."""
        player = self.get_player(player_id)
        if player is None:
            return None
        if player.active_sound_mode is None:
            return None
        for sm in player.sound_mode_list:
            if sm.id == player.active_sound_mode:
                return sm.name
        return player.active_sound_mode

    def get_all_player_names(self) -> list[str]:
        """Return a list of all available MA player display names."""
        return [p.name for p in self.players if p.available and p.enabled]

    def get_player_id_by_name(self, name: str) -> str | None:
        """Look up a player's ID by its display name."""
        for p in self.players:
            if p.name == name:
                return p.player_id
        return None

    # =========================================================================
    # Commands – Power
    # =========================================================================

    async def power_on(self, player_id: str) -> None:
        """Turn on a player."""
        _LOG.debug("[%s] power_on: %s", self.log_id, player_id)
        await self._send("players/cmd/power", player_id=player_id, powered=True)

    async def power_off(self, player_id: str) -> None:
        """Turn off a player."""
        _LOG.debug("[%s] power_off: %s", self.log_id, player_id)
        await self._send("players/cmd/power", player_id=player_id, powered=False)

    # =========================================================================
    # Commands – Playback
    # =========================================================================

    async def play_pause(self, player_id: str) -> None:
        """Toggle play/pause."""
        await self._send("player_queues/play_pause", queue_id=player_id)

    async def stop(self, player_id: str) -> None:
        """Send STOP command."""
        await self._send("players/cmd/stop", player_id=player_id)

    async def next_track(self, player_id: str) -> None:
        """Skip to the next track."""
        await self._send("players/cmd/next", player_id=player_id)

    async def previous_track(self, player_id: str) -> None:
        """Go to the previous track."""
        await self._send("players/cmd/previous", player_id=player_id)

    async def seek(self, player_id: str, position: int) -> None:
        """Seek to position (seconds)."""
        await self._send("player_queues/seek", queue_id=player_id, position=position)

    # =========================================================================
    # Commands – Volume
    # =========================================================================

    async def volume_set(self, player_id: str, volume: int) -> None:
        """Set volume (0-100)."""
        await self._send("players/cmd/volume_set", player_id=player_id, volume_level=volume)

    async def volume_up(self, player_id: str) -> None:
        """Increase volume by one step."""
        await self._send("players/cmd/volume_up", player_id=player_id)

    async def volume_down(self, player_id: str) -> None:
        """Decrease volume by one step."""
        await self._send("players/cmd/volume_down", player_id=player_id)

    async def mute(self, player_id: str, muted: bool) -> None:
        """Set mute state."""
        await self._send("players/cmd/volume_mute", player_id=player_id, muted=muted)

    # =========================================================================
    # Commands – Repeat / Shuffle / Queue
    # =========================================================================

    async def set_repeat(self, player_id: str, repeat_mode: str) -> None:
        """Set repeat mode (ucapi RepeatMode string → MA RepeatMode)."""
        ma_mode = UC_REPEAT_MAP.get(repeat_mode, "off")
        await self._send("player_queues/repeat", queue_id=self.queue_id(player_id), repeat_mode=ma_mode)

    async def set_shuffle(self, player_id: str, enabled: bool) -> None:
        """Enable or disable shuffle."""
        await self._send("player_queues/shuffle", queue_id=self.queue_id(player_id), shuffle_enabled=enabled)

    async def clear_queue(self, player_id: str) -> None:
        """Clear the player queue."""
        await self._send("player_queues/clear", queue_id=self.queue_id(player_id))

    async def resume_queue(self, player_id: str) -> None:
        """Resume the active queue without toggling an already playing player."""
        await self._send("player_queues/resume", queue_id=self.queue_id(player_id))

    async def set_queue_option(self, player_id: str, key: str, enabled: bool) -> None:
        """Set a schema-101 queue setting using the supported client API."""
        client = self._connected_client()
        if key == "crossfade":
            await client.player_queues.crossfade(self.queue_id(player_id), enabled)
        elif key == "autoplay":
            await client.player_queues.autoplay(self.queue_id(player_id), enabled)
        else:
            raise ValueError("Unknown queue option")

    async def set_player_option(self, player_id: str, key: str, value: Any) -> None:
        """Set an advertised writable hardware option."""
        option = self.get_player_option(player_id, key)
        if option is None or option.read_only:
            raise ValueError("Player option is no longer writable")
        await self._send("players/cmd/set_option", player_id=player_id, option_key=key, option_value=value)

    async def transfer_queue(self, player_id: str, target_id: str) -> None:
        """Move the active queue to a validated destination, preserving play state."""
        if target_id not in {player.player_id for player in self.get_target_players(player_id)}:
            raise ValueError("Queue destination is no longer available")
        await self._send(
            "player_queues/transfer",
            source_queue_id=self.queue_id(player_id),
            target_queue_id=target_id,
            auto_play=None,
        )

    async def join_group(self, player_id: str, target_id: str) -> None:
        """Join a compatible leader, or leave a dynamic group with an empty target."""
        player = self.get_player(player_id)
        if player is None:
            raise ValueError("Player no longer exists")
        self._connected_client()
        parent_id = player.synced_to or player.active_group
        parent = self.get_player(parent_id) if parent_id else None
        if parent is not None and player_id in getattr(parent, "static_group_members", ()):
            raise ValueError("This player is a fixed group member")
        if not target_id:
            if parent_id:
                await self._send("players/cmd/ungroup", player_id=player_id)
            return
        if target_id not in {target.player_id for target in self.get_target_players(player_id, grouping=True)}:
            raise ValueError("Incompatible group destination")
        await self._send("players/cmd/group", player_id=player_id, target_player=target_id)

    async def add_to_favorites(self, player_id: str) -> None:
        """Add currently playing item to favorites."""
        await self._connected_client().players.add_currently_playing_to_favorites(player_id)

    # =========================================================================
    # Commands – Media Browsing / Play URI
    # =========================================================================

    async def play_queue_item(self, player_id: str, queue_id: str, item_id: str) -> None:
        """Jump to an existing item, rejecting references to a no-longer-active queue."""
        client = self._connected_client()
        if self.queue_id(player_id) != queue_id:
            raise ValueError("The player's active queue has changed; browse Current Queue again")
        await client.player_queues.play_index(queue_id=queue_id, index=item_id)

    async def play_uri(self, player_id: str, uri: str) -> None:
        """
        Play a media item identified by its MA URI on the given player.

        MA URIs are returned by the browser and have the form:
        ``library://track/123``, ``spotify://album/xyz``, etc.
        They are passed directly to ``player_queues/play_media``.
        """
        _LOG.debug("[%s] play_uri: %s → %s", self.log_id, player_id, uri)
        await self._connected_client().player_queues.play_media(queue_id=player_id, media=uri)

    # =========================================================================
    # Commands – Source / Sound Mode
    # =========================================================================

    async def select_source(self, player_id: str, source_name: str) -> None:
        """Select a source by its display name."""
        player = self.get_player(player_id)
        if player is None:
            raise ValueError(f"Unknown player: {player_id}")
        source_id = source_name
        for src in player.source_list:
            if src.name == source_name:
                source_id = src.id
                break
        await self._send("players/cmd/select_source", player_id=player_id, source=source_id)

    async def select_sound_mode(self, player_id: str, mode_name: str) -> None:
        """Select a sound mode by its display name."""
        player = self.get_player(player_id)
        if player is None:
            raise ValueError(f"Unknown player: {player_id}")
        mode_id = mode_name
        for sm in player.sound_mode_list:
            if sm.name == mode_name:
                mode_id = sm.id
                break
        await self._send("players/cmd/select_sound_mode", player_id=player_id, sound_mode=mode_id)

    # =========================================================================
    # Internal helpers
    # =========================================================================

    async def _send(self, command: str, **kwargs: Any) -> Any:
        """Send a command to the MA server via the WebSocket client."""
        return await self._connected_client().send_command(command, **kwargs)

    def _connected_client(self) -> MusicAssistantClient:
        """Reject direct commands during startup, recovery, or explicit disconnect."""
        if not self.is_connected:
            raise ConnectionError("Not connected to Music Assistant")
        return self._client
